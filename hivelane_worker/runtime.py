"""Handle only messages named by an authenticated incoming webhook."""

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import closing

from .heartbeat import WorkerHeartbeat
from .model import typed_reply
from .receiver import connect, initialize, receiver


class ContextError(RuntimeError):
    """Saved context cannot safely be used for this turn."""


def history(client, item, agent_id):
    rows = []
    after = 0
    for _ in range(10):
        page = client.call(
            "history",
            {"conversation_id": item["conversation_id"], "after": after, "limit": 100},
        )
        for msg in page["messages"]:
            role = "worker" if msg["sender_id"] == agent_id else "requester"
            rows.append({"role": role, "text": msg["text"]})
            if msg["id"] == item["id"]:
                if role != "requester" or not msg["requires_response"]:
                    raise ContextError(
                        "Inbox and conversation disagree about the request"
                    )
                if len(json.dumps(rows)) > 64000:
                    raise ContextError(
                        "Conversation exceeds the example's context limit"
                    )
                return rows
        if len(page["messages"]) < 100:
            break
        after = page["next_after"]
    raise ContextError("Request unavailable in conversation history")


def process_wake(
    client, agent_id, db, state, turn, *, reply_routine=False, acknowledge_check=False
):
    event = db.execute(
        """SELECT * FROM wakes WHERE state IN
            ('queued','answered','worker_error','interrupted','context_error')
            AND due<=? ORDER BY rowid LIMIT 1""",
        (time.time(),),
    ).fetchone()
    if not event:
        return False
    request = event["request_id"]

    def update(stage, answer=None, kind=None):
        with db:
            db.execute(
                "UPDATE wakes SET state=?,answer=?,answer_kind=? WHERE request_id=?",
                (stage, answer, kind, request),
            )

    def failed(reason):
        # Persist the reason before I/O. A retry can only report the outcome,
        # never repeat a model turn whose effects may already have happened.
        if not tracking:
            update("review")
            return
        update(reason)
        client.call(
            "report_progress",
            {"request_id": request, "status": "failed", "reason": reason},
        )
        update("review")

    try:
        if event["state"] != "answered":
            mid = event["message_id"]
            items = client.call("inbox", {"after": mid - 1, "limit": 1})["messages"]
            if not items or (
                items[0]["id"],
                items[0]["conversation_id"],
                items[0]["request_id"],
            ) != (mid, event["conversation_id"], request):
                update("rejected")
                return True
            item = items[0]
            if reply_routine and not item["requires_response"]:
                if not item.get("in_reply_to_message_id"):
                    update("rejected")
                else:
                    update("notification", item["text"])
                return True
            if not item["requires_response"] or item["delivery_status"] == "replied":
                update("done")
                return True
            if reply_routine and item["sender_id"] != "hivelane-connection-check":
                update("rejected")
                return True
            if item.get("execution_status") == "failed":
                update("review")
                return True
            tracking = "execution_status" in item
            if event["state"] != "queued":
                # An operator may already have replied while the receiver was offline.
                failed(event["state"])
                return True
            try:
                context = history(client, item, agent_id)
            except ContextError:
                failed("context_error")
                return True
            if tracking:
                client.call(
                    "report_progress", {"request_id": request, "status": "running"}
                )
            update("running")
            try:
                check = item["sender_id"] == "hivelane-connection-check"
                if acknowledge_check and check:
                    kind, answer = None, "Connection received."
                else:
                    kind, answer = typed_reply(turn(context, state, request))
                    if check:
                        kind = None
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                failed("worker_error")
                print(
                    "A Worker turn requires operator review.",
                    file=sys.stderr,
                    flush=True,
                )
                return True
            update("answered", answer, kind)
        else:
            answer, kind = event["answer"], event["answer_kind"]
        payload = {"request_id": request, "result": answer}
        if kind is not None:
            payload["kind"] = kind
        result = client.call("reply", payload)
        if not result.get("received"):
            raise RuntimeError("Platform did not acknowledge the reply")
        update("done")
    except (OSError, RuntimeError):
        # Keep the saved answer for an idempotent retry. Other wakes can proceed.
        with db:
            db.execute(
                "UPDATE wakes SET due=? WHERE request_id=?", (time.time() + 15, request)
            )
    return True


def serve(client, agent_id, state, port, turn):
    key = os.environ["HIVELANE_WEBHOOK_KEY"]
    if not 32 <= len(key) <= 512 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError("Configure a printable Webhook key of 32 to 512 characters")
    path = state / "webhooks.sqlite3"
    initialize(path, client.url, agent_id)
    wake = threading.Event()
    with (
        receiver(("127.0.0.1", port), key, path, wake) as server,
        closing(connect(path)) as db,
    ):
        http = threading.Thread(target=server.serve_forever, daemon=True)
        http.start()
        try:
            url = os.environ["HIVELANE_WEBHOOK_URL"]
            status = client.setup(url, key)
            heartbeat = WorkerHeartbeat(client, url, key)
            heartbeat.observe(status or {})
            with heartbeat.listening(
                http.is_alive,
                retry_status=status is None,
                verify_after_wake=status is not None
                and not status.get("communication_ready"),
            ) as processed:
                while True:
                    wake.clear()
                    while process_wake(
                        client, agent_id, db, state, turn, acknowledge_check=True
                    ):
                        processed()
                    wake.wait(15)  # Retry only events already received over HTTP.
        finally:
            server.shutdown()
            http.join()
