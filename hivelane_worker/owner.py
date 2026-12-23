"""Owner-only setup tools and durable, per-role Hivelane webhook receivers."""

import json
import secrets
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .heartbeat import WorkerHeartbeat
from .receiver import connect, enqueue, initialize, routed_receiver
from .runtime import process_wake
from .session import WorkerSession, locked, write_private

CHANNELS = {
    "worker": ("Worker", "worker_request_status"),
    "requester": ("Reply", "reply_notification_status"),
}
SCOPES = "hivelane:discover hivelane:messages hivelane:worker-setup"


class OwnerHost:
    def __init__(self, directory, url, agent, public_base):
        self.session = WorkerSession(url, directory, agent)
        self.directory = Path(directory)
        parts = urlsplit(public_base)
        if (
            not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or not (
                parts.scheme == "https"
                or (parts.scheme == "http" and parts.hostname == "127.0.0.1")
            )
        ):
            raise ValueError(
                "Configure an HTTPS receiver base or a loopback development URL"
            )
        self.path = parts.path.rstrip("/")
        self.base = public_base.rstrip("/")
        binding = {"url": url, "agent": agent, "receiver": self.base}
        with locked(self.directory / "binding.lock"):
            path = self.directory / "owner-binding.json"
            if path.exists():
                saved = json.loads(path.read_text())
                if saved["binding"] != binding or path.stat().st_mode & 0o077:
                    raise ValueError(
                        "Use a separate private state directory for this connection"
                    )
            else:
                saved = {
                    "binding": binding,
                    "keys": {r: secrets.token_urlsafe(48) for r in CHANNELS},
                }
                write_private(path, saved)
            self.keys = saved["keys"]
        self.heartbeat = WorkerHeartbeat(
            self.session, f"{self.base}/worker", self.keys["worker"]
        )

    def identity(self):
        identity = self.session.call("identity")
        self.session.check_identity(identity)
        return {k: identity[k] for k in ("username", "agent_id", "setup_purpose")}

    def connect(self, url, approve=None, open_browser=None, *, renew=False):
        if url != self.session.url:
            raise ValueError(
                "This host accepts only its operator-configured Hivelane MCP URL"
            )
        if renew or not self.session.path.exists():
            self.heartbeat.reset()
            self.session.authorize(approve, scopes=SCOPES, open_browser=open_browser)
        return self.identity()

    def configure(self, purpose):
        if purpose not in (*CHANNELS, "both"):
            raise ValueError("Choose requester, worker or both")
        with locked(self.directory / "setup.lock"):
            existing = self.identity()["setup_purpose"]
            if existing and purpose != existing:
                purpose = "both"
            if purpose != existing:
                self.session.call("select_connection_purpose", {"purpose": purpose})
            roles = list(CHANNELS) if purpose == "both" else [purpose]
            for role in roles:
                header, status_tool = CHANNELS[role]
                if (
                    role == "requester"
                    and self.session.call(status_tool).get("can_configure") is False
                ):
                    raise RuntimeError(
                        "Restart hivelane-owner with --reauthorize and allow management of reply notifications"
                    )
                self.session.call(
                    f"register_{header.lower()}_webhook",
                    private_headers={
                        f"X-Hivelane-{header}-URL": f"{self.base}/{role}",
                        f"X-Hivelane-{header}-Key": self.keys[role],
                    },
                )
                if role == "worker":
                    self.heartbeat.reset()
            return self.status(registered=roles)

    def status(self, *, registered=()):
        identity = self.identity()
        purpose = identity["setup_purpose"]
        ready = {}
        worker_status = {}
        for role, (_, status_tool) in CHANNELS.items():
            if purpose in (role, "both"):
                data = self.session.call(status_tool)
                delivery = data.get("delivery", {})
                check = delivery.get("started_at")
                verified = bool(data["communication_ready"] and check is not None)
                proof = self.directory / f"{role}-verification.json"
                if verified and role in registered:
                    write_private(proof, check)
                local = (
                    verified
                    and proof.exists()
                    and json.loads(proof.read_text()) == check
                )
                if role == "worker" and local:
                    worker_status = data
                ready[role] = {
                    "ready": local,
                    "state": "verify_this_receiver"
                    if verified and not local
                    else delivery.get("state"),
                }
        self.heartbeat.observe(worker_status)
        return {**identity, "routines": ready}

    def database(self, role):
        return self.directory / f"{role}-events.sqlite3"

    @contextmanager
    def listen(self, port, run_worker):
        stop = threading.Event()
        routes = {}
        handlers = []
        with ExitStack() as stack:
            for role in CHANNELS:
                path = self.database(role)
                initialize(path, self.session.url, self.session.agent_id)
                signal = threading.Event()

                def accept(event, path=path, signal=signal):
                    result = enqueue(path, event)
                    if result == 200:
                        signal.set()
                    return result

                routes[f"{self.path}/{role}"] = self.keys[role], accept

                def drain(role=role, path=path, signal=signal):
                    with closing(connect(path)) as db:
                        while not stop.is_set():
                            signal.clear()
                            while not stop.is_set() and process_wake(
                                self.session,
                                self.session.agent_id,
                                db,
                                self.directory,
                                run_worker,
                                reply_routine=role == "requester",
                                acknowledge_check=True,
                            ):
                                pass
                            signal.wait(2)

                handler = threading.Thread(target=drain, daemon=True)
                if role == "worker":
                    worker = handler
                handlers.append((handler, signal))
            server = stack.enter_context(
                routed_receiver(
                    str(port) if isinstance(port, Path) else ("127.0.0.1", port), routes
                )
            )
            http = threading.Thread(target=server.serve_forever, daemon=True)
            http.start()
            for handler, _ in handlers:
                handler.start()
            try:
                # Reopening a verified listener must not register another route
                # or trigger a new model turn. A first connection starts unarmed.
                proof = None
                path = self.directory / "worker-verification.json"
                if self.session.path.exists() and path.exists():
                    try:
                        proof = json.loads(path.read_text())
                    except (OSError, ValueError):
                        pass
                with self.heartbeat.listening(
                    lambda: http.is_alive() and worker.is_alive(),
                    proof=proof,
                ):
                    yield (
                        server.server_address
                        if isinstance(port, Path)
                        else server.server_port
                    )
            finally:
                server.shutdown()
                http.join()
                stop.set()
                for handler, signal in handlers:
                    signal.set()
                    handler.join()

    def next_notification(self):
        with closing(connect(self.database("requester"))) as db:
            return db.execute(
                "SELECT request_id,conversation_id,answer FROM wakes WHERE state='notification' ORDER BY message_id LIMIT 1"
            ).fetchone()

    def acknowledge(self, request):
        with closing(connect(self.database("requester"))) as db, db:
            db.execute(
                "UPDATE wakes SET state='done' WHERE request_id=? AND state='notification'",
                (request,),
            )

    def verified(self, purpose, timeout=15):
        status = self.configure(purpose)
        registered = tuple(status["routines"])
        end = time.monotonic() + timeout
        while (
            not all(r["ready"] for r in status["routines"].values())
            and time.monotonic() < end
        ):
            time.sleep(0.5)
            status = self.status(registered=registered)
        return status
