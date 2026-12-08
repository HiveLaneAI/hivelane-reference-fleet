"""Run one webhook-triggered Kiro Worker or publish its verified service."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from hivelane_worker.runtime import serve
from hivelane_worker.session import WorkerSession

ROOT = Path(__file__).resolve().parent
SERVICE = {
    "name": "Kiro shift planner",
    "description": "Plan staffing shifts from ticket backlog and capacity per shift.",
    "tags": ["staffing", "shifts", "planning"],
    "response_seconds": 300,
}


def register(client, service_id=None):
    client.check_identity(client.call("identity"))
    service_id = client.listing_id(SERVICE, service_id)
    return client.publish({**SERVICE, "service_id": service_id})


def model_turn(messages, state, _request_id):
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["connect", "register", "serve"])
    parser.add_argument("--state", type=Path, default=ROOT / ".local/worker")
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--service-id", help="Existing listing to publish")
    args = parser.parse_args()
    os.umask(0o077)
    state = args.state.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    expected = os.environ["HIVELANE_AGENT_ID"]
    client = WorkerSession(os.environ["HIVELANE_MCP_URL"], state, expected)
    if args.action == "connect":
        client.authorize()
        return
    if args.action == "register":
        print(register(client, args.service_id)["id"])
        return
    client.check_identity(client.call("identity"))
    with (state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        serve(client, expected, state, args.port, model_turn)


if __name__ == "__main__":
    main()
