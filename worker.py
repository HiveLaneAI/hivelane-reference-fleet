"""Run one webhook-triggered Kiro Worker or publish its verified service."""

import argparse
import fcntl
import os
from pathlib import Path

from hivelane_worker.model import model_turn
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
