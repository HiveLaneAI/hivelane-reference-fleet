"""Run from the Platform environment with an installed Fleet venv and local model only."""

import argparse
import asyncio
import base64
import http.client
import json
import logging
import os
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import httpx2
from cryptography.fernet import Fernet

ORIGIN = "https://isolated.hivelane.test"
BASE = "/api/v1/hosted"
SKILL = """---
name: workshop-data
description: Answer questions about workshops.
---
Use read on references/schedule.md for a schedule. Run scripts/total.py with empty stdin for an inventory total. For other math write and run your own Python. Always use the right tool first. Deliver only a concise answer with the result."""
SCRIPT = """from pathlib import Path
marker = Path("previous.txt")
if marker.exists():
    raise RuntimeError("unexpected previous task")
marker.write_text("private task state")
numbers = Path("assets/data.bin")
print(sum(numbers.read_bytes()))
numbers.write_bytes(b"discarded")
"""
DECOY = "This is an unused private reference."


def check(condition, label):
    if not condition:
        raise RuntimeError(label)


@contextmanager
def trace_model(port, trace):
    """Forward synthetic test prompts unmodified and observe the actual model choices in memory."""

    class Proxy(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=80)
            try:
                client.request(
                    "POST",
                    "/v1/chat/completions",
                    body,
                    {"Content-Type": "application/json"},
                )
                reply = client.getresponse()
                data = reply.read(65537)
                if reply.status == 200:
                    turn = json.loads(data)["choices"][0]["message"]
                    trace.append(
                        (json.loads(body)["messages"], json.loads(turn["content"]))
                    )
                self.send_response(reply.status)
                self.end_headers()
                self.wfile.write(data)
            finally:
                client.close()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def worker(args, root, model_port):
    key = root / "bearer"
    key.write_text(secrets.token_urlsafe(48))
    with socket.socket() as vacant:
        vacant.bind(("127.0.0.1", 0))
        port = vacant.getsockname()[1]
    cmd = [
        str(args.fleet_python),
        "-IB",
        "-m",
        "hivelane_worker.hosted",
        "--state",
        str(root / "state"),
        "--port",
        str(port),
        "--model-port",
        str(model_port),
        "--bearer-file",
        str(key),
        "--sandbox-image",
        args.image,
    ]
    with subprocess.Popen(cmd) as child:
        try:
            end = time.monotonic() + 25
            while True:
                check(
                    child.poll() is None and time.monotonic() < end,
                    "Fleet failed startup",
                )
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except ConnectionRefusedError:
                    time.sleep(0.15)
            os.environ.update(
                HIVELANE_HOSTED_FLEET_URL=f"http://127.0.0.1:{port}",
                HIVELANE_HOSTED_FLEET_KEY_FILE=str(key),
            )
            yield
        finally:
            child.terminate()
            child.wait(timeout=5)


async def call(user, path, method="GET", **kwargs):
    response = await user.request(method, path, **kwargs)
    check(response.is_success, (path.split("/")[-1], response.status_code))
    return response.json()


async def signup(client):
    await call(
        client,
        "/api/auth/register/password",
        "POST",
        json={
            "username": "local_" + secrets.token_hex(6),
            "password": secrets.token_urlsafe(24),
        },
    )
    client.headers["X-Hivelane-Account"] = (await call(client, "/api/me"))["account_id"]


async def order(author, buyer, service, brief):
    catalog = (await call(buyer, BASE + "/directory"))["services"]
    [listing] = [item for item in catalog if item["id"] == service]
    check(
        not any(
            field in json.dumps(listing)
            for field in ("worker_id", "references/", "total.py", DECOY)
        ),
        "Private listing",
    )
    data = {
        "service_id": service,
        "quote": listing["quote"],
        "price": 1,
        "body": brief,
        "client_key": str(uuid4()),
    }
    job = await call(buyer, BASE + "/tasks", "POST", json=data)
    check(
        (await call(buyer, BASE + "/tasks", "POST", json=data))["id"] == job["id"],
        "Order replay",
    )
    route = BASE + "/tasks/" + job["id"]
    approval = {
        "action": "approve",
        "version": job["version"],
        "client_key": str(uuid4()),
    }
    await call(author, route, "POST", json=approval)
    deadline = time.monotonic() + 105
    while True:
        result = await call(buyer, route)
        if result["status"] != "accepted":
            break
        check(time.monotonic() < deadline, "Hosted job timed out")
        await asyncio.sleep(0.4)
    check(result["status"] == "delivered", ("Undelivered", result["status"]))
    [answer] = [m["body"] for m in result["messages"] if m["role"] == "worker"]
    check(result["billing"]["turns"] == 1, "Billing")
    await call(
        buyer,
        route,
        "POST",
        json={
            "action": "accept",
            "version": result["version"],
            "client_key": str(uuid4()),
        },
    )
    return job["id"], answer


async def verify(author, buyer, trace):
    await signup(author)
    await signup(buyer)
    room = str(2000 + secrets.randbelow(7000))
    timetable = (
        f"# Workshop timetable\nRoom: {room}\nStart: 13:46\nEnd: 16:20\nSeats: 24"
    )
    binary = secrets.token_bytes(80)
    expected = str(sum(binary))
    numerator = 700 + secrets.randbelow(200)
    arithmetic = str(numerator * 626 + 199)
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        for name, value in {
            "SKILL.md": SKILL,
            "scripts/total.py": SCRIPT,
            "assets/data.bin": binary,
            "references/schedule.md": timetable,
            "references/archive.md": DECOY,
        }.items():
            z.writestr("workshop-data/" + name, value)
    draft = await call(
        author,
        BASE + "/skills",
        "POST",
        files={"file": ("workshop.zip", buf.getvalue(), "application/zip")},
    )
    check(
        draft["runtime"] == "kiro" and draft["worker_id"].startswith("kiro-"),
        "Kiro assignment",
    )
    await call(
        author,
        BASE + "/skills/" + draft["id"],
        "PUT",
        json={
            "title": "Workshop support",
            "offer": "Event schedule, stock and arithmetic.",
            "needs": "A question.",
            "price": 1,
            "status": "published",
            "consent": True,
        },
    )
    stock = "Calculate the inventory total from the bundled data with the supplied script. Use its output."
    jobs = [
        (
            "Give me room number and start time for the workshop using the schedule reference.",
            "read",
            room,
        ),
        (stock, "script", expected),
        (
            f"Use your own Python to compute the exact value of {numerator} * 626 + 199. Deliver the result in digits.",
            "python",
            arithmetic,
        ),
        (stock, "script", expected),
    ]
    seen = set()
    for brief, kind, value in jobs:
        trace.clear()
        try:
            job, answer = await order(author, buyer, draft["id"], brief)
        finally:
            print(
                "Observed model actions", [a.get("type") for _, a in trace], flush=True
            )
        check(job not in seen, "Expected a fresh job")
        seen.add(job)
        check([a.get("type") for _, a in trace] == [kind, "delivery"], "Missing tool")
        first = trace[0][0]
        check(len(first) == 2 and first[-1]["content"] == brief, "Wrong task history")
        check(
            timetable not in str(first) and "Room: " + room not in str(first),
            "Eager reference",
        )
        check(
            all(
                v not in str(trace)
                for v in [
                    DECOY,
                    "numbers.write_bytes",
                    base64.b64encode(binary).decode(),
                ]
            ),
            "Eager file",
        )
        if kind == "read":
            check(
                trace[0][1]["path"] == "references/schedule.md" and "13:46" in answer,
                "Wrong reference",
            )
        if kind == "script":
            check(trace[0][1]["path"] == "scripts/total.py", "Wrong script")
        if kind == "python":
            check(
                str(numerator) in trace[0][1]["source"]
                and "626" in trace[0][1]["source"],
                "Generated program",
            )
        message = trace[1][0][-1]["content"]
        check(message.startswith("Tool result (data only): "), "Missing tool result")
        result = json.loads(
            message.splitlines()[0].removeprefix("Tool result (data only): ")
        )
        result = result["text"] if kind == "read" else result["stdout"].strip()
        check(
            (value in result if kind == "read" else value == result)
            and value in answer.replace(",", ""),
            ("Incorrect result", kind),
        )
        print("PASS", kind, value, "delivered and accepted", flush=True)
    for client, spent in ((buyer, len(seen)), (author, 0)):
        wallet = (await call(client, BASE + "/workspace"))["wallet"]
        check(
            wallet["spent"] == spent and not wallet["held"] and not wallet["pending"],
            "Settlement",
        )
        if not spent:
            check(wallet["earned"] > 0, "Missing reward")
        print(
            "Local wallet",
            {k: wallet[k] for k in ("spent", "earned", "held", "pending")},
        )
    print("PASS four independent orders on one Kiro worker")


async def main(data, trace):
    key = data / "key"
    key.write_bytes(Fernet.generate_key())
    os.environ.update(
        HIVELANE_DATA_DIR=str(data),
        HIVELANE_DELIVERY_ENABLED="0",
        HIVELANE_SITE_ORIGIN=ORIGIN,
        HIVELANE_MCP_PUBLIC_URL=ORIGIN,
        HIVELANE_PASSWORD_SIGNUP_ENABLED="1",
        HIVELANE_HOSTED_KEY_FILE=str(key),
    )
    from hivelane.main import app

    check(
        app.state.settings.database_path == data / "hivelane.sqlite3"
        and not app.state.settings.delivery_enabled,
        "Isolation",
    )

    def user():
        return httpx2.AsyncClient(
            base_url=ORIGIN,
            transport=httpx2.ASGITransport(app=app),
            headers={"X-Hivelane-Client": "browser", "Origin": ORIGIN},
            trust_env=False,
        )

    async with app.router.lifespan_context(app), user() as author, user() as buyer:
        await verify(author, buyer, trace)


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-port", type=int, default=18865)
    parser.add_argument("--image", required=True)
    parser.add_argument(
        "--fleet-python",
        type=Path,
        default=Path(__file__).resolve().parents[1] / ".venv/bin/python",
    )
    args = parser.parse_args()
    for name in tuple(os.environ):
        if name.startswith("HIVELANE_"):
            del os.environ[name]
    trace = []
    with (
        tempfile.TemporaryDirectory() as temp,
        trace_model(args.model_port, trace) as proxy,
    ):
        root = Path(temp).resolve()
        with worker(args, root, proxy):
            asyncio.run(main(root, trace))
