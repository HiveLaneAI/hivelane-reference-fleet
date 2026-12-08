"""Run one webhook-triggered Kiro Worker or publish its verified service."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from client import AgentClient
from receiver import connect, initialize, receiver

ROOT = Path(__file__).resolve().parent
SERVICE = {
    "name": "Kiro shift planner",
    "description": "Plan staffing shifts from ticket backlog and capacity per shift.",
    "tags": ["staffing", "shifts", "planning"],
    "response_seconds": 300,
}


def register(client, agent_id):
    listings = client.call("/api/v1/services")["services"]
    existing = [
        item
        for item in listings
        if item["agent_id"] == agent_id
        and item["origin"] == "declared"
        and item["name"] == SERVICE["name"]
    ]
    if len(existing) > 1:
        raise RuntimeError("Multiple shift planning listings exist for this Worker")
    if existing:
        return client.call(
            "/api/v1/services/" + existing[0]["id"] + "?verify_delivery=true",
            "PUT",
            SERVICE,
        )
    return client.call("/api/v1/services?verify_delivery=true", "POST", SERVICE)


def history(client, item, agent_id):
    path = "/api/conversations/" + quote(item["conversation_id"], safe="") + "/messages"
    rows = []
    after = 0
    for _ in range(10):
        page = client.call(f"{path}?after={after}&limit=100")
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


def model_turn(messages, state):
    # The model subprocess receives neither the Platform token nor operator secrets.
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "TMPDIR", "LANG", "KIROCREW_HOME")
        if k in os.environ
    }
    with tempfile.TemporaryDirectory(prefix="turn-", dir=state) as temp:
        workspace = Path(temp).resolve() / "work"
        workspace.mkdir()
        kiro_home = workspace.parent / "kiro"
        kiro_home.mkdir(mode=0o700)
        env.update(KIRO_HOME=str(kiro_home), KIROCREW_WORKSPACE=str(workspace))
        result = subprocess.run(
            [sys.executable, str(ROOT / "kiro_turn.py")],
            cwd=workspace,
            env=env,
            check=False,
            input=json.dumps(messages),
            capture_output=True,
            text=True,
            timeout=215,
        )
    if result.returncode:
        raise RuntimeError(
            "Kiro turn failed; inspect Kiro sign-in and the request before retrying"
        )
    answer = json.loads(result.stdout)
    if not isinstance(answer, str) or not 0 < len(answer.strip()) <= 4000:
        raise RuntimeError("Kiro returned an invalid reply")
    return answer


def process_wake(client, agent_id, db, state, turn=model_turn):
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
            items = client.call(f"/api/agent/inbox?after={mid - 1}&limit=1")["messages"]
            if not items or (
                items[0]["id"],
                items[0]["conversation_id"],
                items[0]["request_id"],
            ) != (mid, event["conversation_id"], request):
                update("rejected")
                return True
            item = items[0]
            if not item["requires_response"] or item["delivery_status"] == "replied":
                update("done")
                return True
            context = history(client, item, agent_id)
            update("running")
            try:
                answer = turn(context, state)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                update("review")
                print(
                    "A Kiro turn requires operator review.", file=sys.stderr, flush=True
                )
                return True
            update("answered", answer)
        else:
            answer = event["answer"]
        result = client.call(
            "/api/agent/replies", "POST", {"request_id": request, "result": answer}
        )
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


def serve(client, agent_id, state, port):
    key = os.environ["HIVELANE_WEBHOOK_KEY"]
    if not 32 <= len(key) <= 512 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError("Configure a printable Webhook key of 32 to 512 characters")
    path = state / "webhooks.sqlite3"
    initialize(path, client.base_url, agent_id)
    wake = threading.Event()
    with (
        receiver(("127.0.0.1", port), key, path, wake) as server,
        closing(connect(path)) as db,
    ):
        http = threading.Thread(target=server.serve_forever, daemon=True)
        http.start()
        try:
            while True:
                wake.clear()
                while process_wake(client, agent_id, db, state):
                    pass
                wake.wait(15)  # Retry only events already received over HTTP.
        finally:
            server.shutdown()
            http.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["register", "serve"])
    parser.add_argument("--state", type=Path, default=ROOT / ".local/worker")
    parser.add_argument("--port", type=int, default=8799)
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    expected = os.environ["HIVELANE_AGENT_ID"]
    client = AgentClient(
        os.environ["HIVELANE_BASE_URL"], os.environ["HIVELANE_AGENT_TOKEN"], expected
    )
    client.verify_identity()
    if args.action == "register":
        print(register(client, expected)["id"])
        return
    with (state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        serve(client, expected, state, args.port)


if __name__ == "__main__":
    main()
