"""Handle only messages named by an authenticated incoming webhook."""

import json
import os
import subprocess
import sys
import threading
import time
from contextlib import closing

from .receiver import connect, initialize, receiver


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
                    raise RuntimeError(
                        "Inbox and conversation disagree about the request"
                    )
                if len(json.dumps(rows)) > 64000:
                    raise RuntimeError(
                        "Conversation exceeds the example's context limit"
                    )
                return rows
        if len(page["messages"]) < 100:
            break
        after = page["next_after"]
    raise RuntimeError("Request unavailable in conversation history")


def process_wake(
    client, agent_id, db, state, turn, *, reply_routine=False, acknowledge_check=False
):
    event = db.execute(
        "SELECT * FROM wakes WHERE state IN ('queued','answered') AND due<=? ORDER BY rowid LIMIT 1",
        (time.time(),),
    ).fetchone()
    if not event:
        return False
    request = event["request_id"]

    def update(stage, answer=None):
        with db:
            db.execute(
                "UPDATE wakes SET state=?,answer=? WHERE request_id=?",
                (stage, answer, request),
            )

    try:
        if event["state"] == "queued":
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
            context = history(client, item, agent_id)
            update("running")
            try:
                if (
                    acknowledge_check
                    and item["sender_id"] == "hivelane-connection-check"
                ):
                    answer = "Connection received."
                else:
                    answer = turn(context, state, request)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                update("review")
                print(
                    "A Worker turn requires operator review.",
                    file=sys.stderr,
                    flush=True,
                )
                return True
            update("answered", answer)
        else:
            answer = event["answer"]
        result = client.call("reply", {"request_id": request, "result": answer})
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
            client.setup(os.environ["HIVELANE_WEBHOOK_URL"], key)
            while True:
                wake.clear()
                while process_wake(client, agent_id, db, state, turn):
                    pass
                wake.wait(15)  # Retry only events already received over HTTP.
        finally:
            server.shutdown()
            http.join()
