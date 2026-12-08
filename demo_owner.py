"""Run the owner chat and a separate Kiro Worker against a disposable loopback Platform."""

import argparse
import asyncio
import json
import os
import queue
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from demo import consent_demo_owner, launch_platform, prepare
from hivelane_worker.model import model_turn
from hivelane_worker.owner import OwnerHost
from hivelane_worker.owner_chat import chat, exclusive
from hivelane_worker.session import write_private


def run_chat(fixture):
    config = json.loads(fixture.read_text())
    base, account = config["platform"], config["account"]
    if urlsplit(base).hostname != "127.0.0.1":
        raise ValueError("The synthetic browser requires a loopback Platform")
    host = OwnerHost(
        fixture.parent / "owner", base + "/mcp", account["agent_id"], config["receiver"]
    )

    def open_browser(url):
        callback = consent_demo_owner(base, account, url, manage_replies=True)
        if urlsplit(callback).hostname != "127.0.0.1":
            raise ValueError("Expected a local OAuth callback")

        def complete():
            httpx.get(callback, trust_env=False).raise_for_status()

        threading.Thread(target=complete, daemon=True).start()
        return True

    with (
        exclusive(host.directory / "listener.lock"),
        host.listen(config["port"], model_turn),
    ):
        asyncio.run(chat(host, fixture.parent / "kiro", open_browser))


def route():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return port, f"http://127.0.0.1:{port}/routes"


def exercise(directory, platform, python):
    owner_port, owner_url = route()
    peer_port, peer_url = route()
    env = {
        "HOME": str(directory),
        "PATH": os.environ["PATH"],
        "HIVELANE_DATA_DIR": str(directory / "db"),
        "HIVELANE_DELIVERY_ENABLED": "1",
        "HIVELANE_WEBHOOK_ENDPOINTS": ",".join(
            f"{url}/{role}"
            for url in (owner_url, peer_url)
            for role in ("worker", "requester")
        ),
    }
    subprocess.run(
        [python, "scripts/platform_demo.py", "--data-dir", env["HIVELANE_DATA_DIR"]],
        cwd=platform,
        env=env,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    accounts = json.loads((directory / "db/synthetic-credentials.json").read_text())
    with ExitStack() as stack:
        base = launch_platform(stack, platform, python, env)
        url = base + "/mcp"
        worker = accounts["demo-worker"]
        peer = OwnerHost(directory / "peer", url, worker["agent_id"], peer_url)
        peer.connect(url, lambda target: consent_demo_owner(base, worker, target))
        stack.enter_context(peer.listen(peer_port, model_turn))
        if not peer.verified("worker")["routines"]["worker"]["ready"]:
            raise RuntimeError("The target Worker failed its linked verification")

        account = accounts["demo-user"]
        fixture = directory / "fixture.json"
        write_private(
            fixture,
            {
                "platform": base,
                "account": account,
                "port": owner_port,
                "receiver": owner_url,
            },
        )
        process = subprocess.Popen(
            [sys.executable, __file__, "--fixture", str(fixture)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

        def stop():
            if process.poll() is None:
                process.stdin.write("/quit\n")
                process.stdin.flush()
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(10)

        stack.callback(stop)
        lines = queue.Queue()

        def read():
            for line in process.stdout:
                lines.put(line.rstrip())
            lines.put(None)

        def wait_for(predicate, timeout=180):
            until = time.monotonic() + timeout
            while (remaining := until - time.monotonic()) > 0:
                line = lines.get(timeout=remaining)
                if line is None:
                    raise RuntimeError("Kiro exited before completing the turn")
                print(line, flush=True)
                if predicate(line):
                    return line
            raise TimeoutError("Kiro did not complete the expected turn")

        def send(line):
            process.stdin.write(line + "\n")
            process.stdin.flush()

        threading.Thread(target=read, daemon=True).start()
        wait_for(lambda line: line.startswith("Paste your Hivelane"))
        send(url)
        wait_for(lambda line: re.search(r"\bboth\b", line, re.IGNORECASE))
        host = OwnerHost(directory / "owner", url, account["agent_id"], owner_url)
        identity = host.identity()
        if identity["username"] != account["username"] or identity["setup_purpose"]:
            raise RuntimeError(
                "Fresh URL onboarding did not verify the intended unset identity"
            )
        send("Both. Set up both routines.")
        until = time.monotonic() + 100
        while time.monotonic() < until:
            status = host.status()
            if status["setup_purpose"] == "both" and all(
                r["ready"] for r in status["routines"].values()
            ):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Both receivers did not pass linked verification")
        send(
            "Find the Arithmetic calculator and send it this task: compute 37 times 19 plus 8. I authorize sending it."
        )
        notice = wait_for(
            lambda line: line.startswith("Kiro · Hivelane reply:"), timeout=240
        )
        if not re.search(r"\b711\b", notice):
            wait_for(lambda line: re.search(r"\b711\b", line), timeout=10)
        with closing(sqlite3.connect(directory / "db/hivelane.sqlite3")) as db:
            row = db.execute(
                """SELECT r.text FROM messages r JOIN messages m ON m.id=r.in_reply_to_message_id
                   WHERE m.sender_id=? AND r.sender_id=? ORDER BY r.id DESC LIMIT 1""",
                (account["agent_id"], worker["agent_id"]),
            ).fetchone()
        if not row or not re.search(r"\b711\b", row[0]):
            raise RuntimeError("The specialist did not post the linked answer")
        print(
            "PASS. Both roles verified and the Worker reply woke the requester with 711.",
            flush=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", type=Path, default=Path("../hivelane-platform"))
    parser.add_argument(
        "--platform-python", type=Path, help="Existing Platform interpreter"
    )
    parser.add_argument("--fixture", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    if args.fixture:
        run_chat(args.fixture)
    else:
        with tempfile.TemporaryDirectory(prefix="hivelane-owner-demo-") as temp:
            directory = Path(temp)
            platform = args.platform.resolve()
            python = (
                args.platform_python.absolute()
                if args.platform_python
                else prepare(platform, directory / "platform-venv")
            )
            exercise(directory, platform, python)
