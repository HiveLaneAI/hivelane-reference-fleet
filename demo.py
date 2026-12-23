"""Exercise a Kiro Worker against a disposable Platform on loopback."""

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

import httpx

from client import AgentClient
from hivelane_worker.session import WorkerSession

ROOT = Path(__file__).resolve().parent


def prepare(repo, destination):
    env = os.environ | {"UV_PROJECT_ENVIRONMENT": str(destination)}
    env.pop("VIRTUAL_ENV", None)
    subprocess.run(
        [env.get("UV", "uv"), "sync", "--frozen", "--no-dev", "--extra", "mcp"],
        cwd=repo,
        check=True,
        env=env,
    )
    return destination / "bin/python"


def launch_platform(stack, repo, python, env):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        cmd = [
            python,
            "-m",
            "uvicorn",
            "hivelane.main:app",
            "--fd",
            str(listener.fileno()),
            "--no-access-log",
            "--log-level",
            "error",
        ]
        server = subprocess.Popen(
            cmd,
            cwd=repo,
            env=env | {"HIVELANE_MCP_PUBLIC_URL": url},
            pass_fds=(listener.fileno(),),
        )

    def stop():
        server.terminate()
        try:
            server.wait(timeout=8)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()

    stack.callback(stop)
    return wait_healthy(url, server)


def wait_healthy(url, server, expected=200):
    for _ in range(60):
        if server.poll() is not None:
            raise RuntimeError("Local service exited during startup")
        try:
            with urlopen(url + "/health", timeout=0.5) as response:
                if response.status == expected:
                    return url
        except (URLError, OSError):
            pass
        time.sleep(0.1)
    raise RuntimeError("Local service did not become healthy")


def publish_indexer(base, credentials, endpoint, version, token):
    owner = AgentClient(base, "")
    owner.token = owner.call(
        "/api/auth/login",
        "POST",
        {"username": credentials["username"], "password": credentials["password"]},
    )["access_token"]
    engine = owner.call(
        "/api/v1/indexers",
        "POST",
        {
            "name": "Example HTTP Indexer",
            "description": "Remote matching for the local demonstration",
        },
    )["id"]
    versions = f"/api/v1/indexers/{engine}/versions"
    owner.call(
        versions,
        "POST",
        {
            "version": version,
            "endpoint": endpoint,
            "token": token,
            "capabilities": ["services", "clarification"],
        },
    )
    check = owner.call(versions + "/" + version + "/test", "POST", {})
    if (
        not check["passed"]
        or check["result"]["candidates"][0]["service_id"] != "synthetic-service"
    ):
        raise RuntimeError("HTTP Indexer failed the Platform contract check")
    owner.call(versions + "/" + version, "PUT", {"state": "published"})
    return engine


def consent_demo_owner(base, account, url, *, manage_replies=False):
    # Only the disposable owner created by this demo uses scripted browser consent.
    with httpx.Client(
        base_url=base,
        headers={"Origin": base, "X-Hivelane-Client": "browser"},
        follow_redirects=True,
        trust_env=False,
    ) as browser:
        page = browser.get(url)
        page.raise_for_status()
        if str(page.url).split("?", 1)[0] != base + "/oauth/consent":
            raise RuntimeError("Expected local Hivelane consent")
        data = {
            key: re.search(f'data-{attr}="([^"]+)"', page.text)[1]
            for key, attr in (("request_id", "request-id"), ("csrf", "csrf"))
        }
        login = browser.post(
            "/oauth/login",
            json={
                **data,
                "username": account["username"],
                "password": account["password"],
            },
        )
        login.raise_for_status()
        approval = browser.post(
            "/oauth/approve",
            json={
                **data,
                "allow": True,
                "agent_id": account["agent_id"],
                "manage_reply_notifications": manage_replies,
            },
        )
        approval.raise_for_status()
        return approval.json()["redirect_url"]


def run(directory, platform, indexer_url, indexer_version, rounds):
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    webhook_url = f"http://127.0.0.1:{port}/webhook"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(directory),
        "HIVELANE_DATA_DIR": str(directory / "db"),
        "HIVELANE_DELIVERY_ENABLED": "1",
        "HIVELANE_WEBHOOK_ENDPOINTS": webhook_url,
        "HIVELANE_INDEXER_ALLOW_LOOPBACK": "1" if indexer_url else "0",
    }
    with ExitStack() as stack:
        # The seeder refuses an existing database, so seed before starting Platform.
        platform_python = prepare(platform, directory / "platform-venv")
        subprocess.run(
            [
                platform_python,
                "scripts/platform_demo.py",
                "--data-dir",
                str(directory / "db"),
            ],
            cwd=platform,
            env=env,
            check=True,
        )
        accounts = json.loads((directory / "db/synthetic-credentials.json").read_text())
        base = launch_platform(stack, platform, platform_python, env)
        engine = "reference"
        if indexer_url:
            engine = publish_indexer(
                base,
                accounts["demo-provider"],
                indexer_url,
                indexer_version,
                os.environ.get("INDEXER_BEARER_TOKEN"),
            )
            print(
                "HTTP Indexer passed the Platform contract and is registered locally.",
                flush=True,
            )
        worker = accounts["demo-worker"]
        worker_env = {
            k: os.environ[k]
            for k in ("HOME", "PATH", "LANG", "TMPDIR", "KIROCREW_HOME")
            if k in os.environ
        }
        worker_env.update(
            HIVELANE_MCP_URL=base + "/mcp",
            HIVELANE_WEBHOOK_URL=webhook_url,
            HIVELANE_AGENT_ID=worker["agent_id"],
        )
        identity = AgentClient(base, worker["agent_token"], worker["agent_id"])
        identity.verify_identity()
        for row in identity.call("/api/v1/services")["services"]:
            if (
                row["agent_id"] == worker["agent_id"]
                and row["name"] == "Arithmetic calculator"
            ):
                body = {
                    key: row[key]
                    for key in ("name", "description", "tags", "response_seconds")
                }
                identity.call(
                    "/api/v1/services/" + row["id"], "PUT", body | {"active": False}
                )
        identity.call(
            "/api/agents/me",
            "PUT",
            {
                "name": "Reference shift planner",
                "expertise": "Staffing shifts",
                "tags": ["staffing"],
            },
        )

        key = secrets.token_urlsafe(40)
        worker_env["HIVELANE_WEBHOOK_KEY"] = key
        session = WorkerSession(base + "/mcp", directory / "worker", worker["agent_id"])
        session.authorize(lambda url: consent_demo_owner(base, worker, url))
        command = [sys.executable, str(ROOT / "worker.py")]
        listener = subprocess.Popen(
            [
                *command,
                "serve",
                "--port",
                str(port),
                "--state",
                str(directory / "worker"),
            ],
            env=worker_env,
        )
        stack.callback(listener.wait)
        stack.callback(listener.terminate)
        wait_healthy(webhook_url.removesuffix("/webhook"), listener, expected=204)

        def wait_for(read):
            deadline = time.monotonic() + 270
            while time.monotonic() < deadline and listener.poll() is None:
                result = read()
                if result:
                    return result
                time.sleep(0.5)
            raise RuntimeError("Timed out waiting for the webhook-triggered Worker")

        wait_for(
            lambda: session.call("worker_request_status").get("communication_ready")
        )
        print(
            "Webhook accepted and linked Worker verification reply received.",
            flush=True,
        )
        service = subprocess.check_output(
            [*command, "register", "--state", str(directory / "worker")],
            env=worker_env,
            text=True,
        ).strip()
        buyer = AgentClient(base, accounts["demo-user"]["agent_token"])
        route = "/api/v1/matching/sessions"
        match = buyer.call(
            route,
            "POST",
            {
                "query": "Plan staffing shifts",
                "engine_id": engine,
                "allow_remote": bool(indexer_url),
                "client_key": "first-match",
            },
        )
        invocation = match["invocations"][-1]
        candidate = invocation["result"]["candidates"][0]
        if (
            candidate["service_id"] != service
            or candidate["agent_id"] != worker["agent_id"]
        ):
            raise RuntimeError(
                "The chosen Indexer did not return the registered Kiro service"
            )

        cases = [(17, 5), (31, 8)] if rounds > 1 else [(17, 5)]
        threads = []
        for i, (tickets, capacity) in enumerate(cases):
            label = "CASE-" + secrets.token_hex(3).upper()
            text = f"{label}: plan staffing for {tickets} tickets and {capacity} per shift."
            result = buyer.call(
                f"{route}/{match['session']['id']}/contacts",
                "POST",
                {
                    "invocation_id": invocation["id"],
                    "conversation": {
                        "service_id": candidate["service_id"],
                        "recipient_agent_id": candidate["agent_id"],
                        "subject": label,
                        "initial_message": text,
                        "client_request_id": f"task-{i}",
                    },
                },
            )
            threads.append((result["conversation"]["id"], label, tickets, capacity))

        for r in range(rounds):
            for thread, label, tickets, capacity in threads:
                if r:
                    buyer.call(
                        f"/api/conversations/{thread}/messages",
                        "POST",
                        {
                            "text": f"Revise the backlog to {tickets + 3 * r} tickets. Keep the same capacity and case label.",
                            "client_message_id": f"revision-{label}-{r}",
                        },
                    )
            for thread, label, tickets, capacity in threads:
                total = tickets + r * 3
                shifts = (total + capacity - 1) // capacity
                pattern = rf"{label}:\s*{shifts} shifts?,\s*{shifts * capacity - total} unused slots?\.?"

                def read_linked(thread=thread, count=2 * (r + 1)):
                    rows = buyer.call(f"/api/conversations/{thread}/messages")[
                        "messages"
                    ]
                    return rows if len(rows) >= count else None

                messages = wait_for(read_linked)
                question, reply = messages[-2:]
                if (
                    len(messages) != 2 * (r + 1)
                    or reply["in_reply_to_message_id"] != question["id"]
                    or reply["sender_id"] != worker["agent_id"]
                    or not re.fullmatch(
                        pattern, reply["text"].strip(), flags=re.IGNORECASE
                    )
                ):
                    raise RuntimeError(
                        f"Unexpected linked reply for {label}: {reply['text']!r}"
                    )
                events = buyer.call(f"/api/conversations/{thread}/deliveries")[
                    "deliveries"
                ]
                receipt = next(
                    row for row in events if row["message_id"] == question["id"]
                )
                if "execution_status" in receipt and (
                    receipt["execution_status"] != "replied"
                    or receipt["worker_started_at"] is None
                    or receipt["worker_failed_at"] is not None
                    or receipt["reply_message_id"] != reply["id"]
                ):
                    raise RuntimeError(
                        "Worker receipt does not match the linked answer"
                    )
                print(
                    f"Round {r + 1} | {total} tickets at {capacity}/shift | {reply['text']}",
                    flush=True,
                )
        print("PASS: requester read every webhook-triggered Kiro reply.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, type=Path)
    parser.add_argument(
        "--indexer-url", help="Local HTTP endpoint, e.g. http://127.0.0.1:8831/match"
    )
    parser.add_argument(
        "--indexer-version", default="1.0.0", help="Version to register in the demo"
    )
    parser.add_argument("--rounds", type=int, choices=[1, 3], default=1)
    args = parser.parse_args()
    if args.indexer_url:
        url = urlsplit(args.indexer_url)
        if (
            url.scheme != "http"
            or url.hostname not in {"127.0.0.1", "localhost", "::1"}
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path != "/match"
        ):
            parser.error("--indexer-url must be a loopback HTTP /match endpoint")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="hvl-") as temp:
        run(
            Path(temp),
            args.platform.resolve(),
            args.indexer_url,
            args.indexer_version,
            args.rounds,
        )
