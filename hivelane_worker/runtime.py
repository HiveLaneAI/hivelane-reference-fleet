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

MAX_ATTEMPTS = 3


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

    stage, attempts = event["state"], event["attempts"] + 1

    def update(next_stage, *, error=None, answer=None, kind=None, count=0):
        nonlocal stage, attempts
        # Only completion discards a saved callback. Retain its exact kind,
        # text and a sanitized reason when operator review is required.
        with db:
            db.execute(
                """UPDATE wakes SET state=?,attempts=?,last_error=COALESCE(?,last_error),
                   answer=CASE WHEN ?='done' THEN NULL ELSE COALESCE(?,answer) END,
                   answer_kind=CASE WHEN ?='done' THEN NULL ELSE COALESCE(?,answer_kind) END
                   WHERE request_id=?""",
                (
                    next_stage,
                    count,
                    error,
                    next_stage,
                    answer,
                    next_stage,
                    kind,
                    request,
                ),
            )
        stage, attempts = next_stage, count

    def open_request():
        mid = event["message_id"]
        page = client.call("inbox", {"after": mid - 1, "limit": 1})
        if not isinstance(page, dict) or not isinstance(page.get("messages"), list):
            raise ContextError("Missing inbox receipt")
        items = page["messages"]
        if (
            not items
            or not isinstance(items[0], dict)
            or (
                items[0].get("id"),
                items[0].get("conversation_id"),
                items[0].get("request_id"),
            )
            != (mid, event["conversation_id"], request)
        ):
            update("rejected" if stage == "queued" else "review", error="unavailable")
            return
        item = items[0]
        if type(item.get("requires_response")) is not bool or (
            item["requires_response"]
            and not isinstance(item.get("delivery_status"), str)
        ):
            raise RuntimeError("Incomplete inbox receipt")
        if reply_routine and not item["requires_response"]:
            if not item.get("in_reply_to_message_id"):
                update("rejected")
            else:
                update("notification", answer=item["text"])
            return
        if not item["requires_response"] or item["delivery_status"] == "replied":
            update("done")
            return
        if reply_routine and item["sender_id"] != "hivelane-connection-check":
            update("rejected")
            return
        if item.get("execution_status") == "failed" or item["delivery_status"] in (
            "failed",
            "expired",
            "canceled",
            "cancelled",
            "declined",
        ):
            update("review", error="closed")
            return
        return item

    def failed(reason, item=None, error=None):
        # Commit the transition before any further I/O. Even a lost progress
        # acknowledgement can only lead to another status check, never a reply.
        if stage != reason:
            update(reason, error=error, count=1)
        if item is None:
            item = open_request()
        if item is None:
            return
        if "execution_status" in item:
            result = client.call(
                "report_progress",
                {"request_id": request, "status": "failed", "reason": reason},
            )
            if (
                not isinstance(result, dict)
                or result.get("execution_status") != "failed"
            ):
                raise RuntimeError("Missing progress receipt")
        update("review")

    try:
        # Charge the attempt before I/O so restarts cannot reset the budget.
        # One final read after the last reply can reconcile a lost receipt.
        limit = MAX_ATTEMPTS + (stage == "answered")
        if attempts > limit:
            update("review")
            return True
        update(stage, count=attempts)
        item = open_request()
        if item is None:
            return True
        if stage == "answered" and attempts > MAX_ATTEMPTS:
            failed("worker_error", item)
            return True
        if stage != "answered":
            if stage != "queued":
                failed(stage, item)
                return True
            try:
                context = history(client, item, agent_id)
            except ContextError:
                failed("context_error", item)
                return True
            if "execution_status" in item:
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
                failed("worker_error", item)
                print(
                    "A Worker turn requires operator review.",
                    file=sys.stderr,
                    flush=True,
                )
                return True
            update("answered", answer=answer, kind=kind, count=1)
        else:
            answer, kind = event["answer"], event["answer_kind"]
        payload = {"request_id": request, "result": answer}
        if kind is not None:
            payload["kind"] = kind
        try:
            result = client.call("reply", payload)
            if not isinstance(result, dict) or result.get("received") is not True:
                raise RuntimeError("Platform did not acknowledge the reply")
        except (OSError, RuntimeError) as error:
            status = getattr(error, "status", None)
            code = f"reply_{status}" if type(status) is int else "reply_unconfirmed"
            if status in (400, 409, 422):
                failed("worker_error", error=code)
                return True
            if status in (401, 403, 404):
                update("review", error=code)
                return True
            update("answered", error=code, count=attempts)
            raise
        update("done")
    except (OSError, RuntimeError) as error:
        limit = MAX_ATTEMPTS + (stage == "answered")
        if attempts >= limit or getattr(error, "status", None) in (401, 403, 404):
            update("review")
        else:
            with db:
                db.execute(
                    "UPDATE wakes SET due=? WHERE request_id=?",
                    (time.time() + 15 * 2 ** (attempts - 1), request),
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
