"""Publish one service and process a page from its Hivelane inbox."""

import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from client import AgentClient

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
        return client.call("/api/v1/services/" + existing[0]["id"], "PUT", SERVICE)
    return client.call("/api/v1/services", "POST", SERVICE)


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


def process_page(client, agent_id, db, state, turn=model_turn):
    db.execute(
        "CREATE TABLE IF NOT EXISTS progress (singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
        "origin TEXT, agent TEXT, cursor INTEGER)"
    )
    # The single pending row survives a crash between model execution and posting.
    db.execute(
        "CREATE TABLE IF NOT EXISTS pending (request_id TEXT PRIMARY KEY, answer TEXT)"
    )
    db.execute(
        "INSERT OR IGNORE INTO progress VALUES(1,?,?,0)", (client.base_url, agent_id)
    )
    origin, subject, cursor = db.execute(
        "SELECT origin,agent,cursor FROM progress"
    ).fetchone()
    if (origin, subject) != (client.base_url, agent_id):
        raise RuntimeError(
            "Use a separate state directory for each platform and Worker"
        )
    db.commit()
    page = client.call(f"/api/agent/inbox?after={cursor}&limit=100")
    count = 0
    for item in page["messages"]:
        request = item["request_id"]
        if item["requires_response"] and item["delivery_status"] != "replied":
            pending = db.execute(
                "SELECT answer FROM pending WHERE request_id=?", (request,)
            ).fetchone()
            if pending is None:
                context = history(client, item, agent_id)
                with db:
                    db.execute("INSERT INTO pending VALUES(?,NULL)", (request,))
                answer = turn(context, state)
                with db:
                    db.execute(
                        "UPDATE pending SET answer=? WHERE request_id=?",
                        (answer, request),
                    )
            else:
                answer = pending[0]
                if answer is None:
                    raise RuntimeError(
                        f"Model outcome uncertain for request {request}; review before retry"
                    )
            receipt = client.call(
                "/api/agent/replies", "POST", {"request_id": request, "result": answer}
            )
            if not receipt.get("received"):
                raise RuntimeError("Platform did not acknowledge the reply")
            count += 1
        with db:
            db.execute("DELETE FROM pending WHERE request_id=?", (request,))
            db.execute("UPDATE progress SET cursor=?", (item["id"],))
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["register", "once", "serve"])
    parser.add_argument("--state", type=Path, default=ROOT / ".local/worker")
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    expected = os.environ["HIVELANE_AGENT_ID"]
    client = AgentClient(
        os.environ["HIVELANE_BASE_URL"], os.environ["HIVELANE_AGENT_TOKEN"], expected
    )
    client.verify_identity()
    with (state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "register":
            print(register(client, expected)["id"])
        else:
            with closing(sqlite3.connect(state / "inbox.sqlite3")) as db:
                while True:
                    count = process_page(client, expected, db, state)
                    if count or args.action == "once":
                        print(f"Confirmed replies: {count}", flush=True)
                    if args.action == "once":
                        return
                    time.sleep(5)


if __name__ == "__main__":
    main()
