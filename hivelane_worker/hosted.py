"""Authenticated loopback worker pool for private skill packages."""

import argparse
import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID, uuid4

from .hosted_tools import MAX_STEPS
from .model import typed_reply
from .sandbox import SandboxError, execute
from .skill_files import is_script, unique, unpack

MAX_WIRE = 2 * 1024 * 1024
TURN_SCRIPT = Path(__file__).resolve().with_name("hosted_turn.py")


def read_key(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        info = os.fstat(f.fileno())
        key = f.read(514).removesuffix(b"\n")
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or not re.fullmatch(rb"[A-Za-z0-9_-]{32,512}", key)
        ):
            raise ValueError("Expected a private, owner-only 0600 bearer file")
    return key.decode("ascii")


def valid_text(value, limit):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and bool(value.strip())
        and "\0" not in value
        and bool(value.encode("utf-8"))
    )


def identifier(value):
    return isinstance(value, str) and str(UUID(value)) == value


def valid_turn(data):
    if (
        set(data) - {"files"}
        != {"skill_id", "worker_id", "turn_id", "skill", "history"}
        or not identifier(data["turn_id"])
        or not isinstance(data["worker_id"], str)
        or not re.fullmatch(r"kiro-[0-9a-f-]{36}", data["worker_id"])
        or not valid_text(data["skill"], 262144)
        or len(data["skill"].encode()) > 262144
    ):
        return False
    rows = data["history"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 11:
        return False
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"role", "body", "kind"}
            or not valid_text(row["body"], 4000)
            or (row["role"], row["kind"])
            not in (("buyer", None), ("worker", "question"), ("worker", "delivery"))
        ):
            return False
    return rows[-1]["role"] == "buyer"


def guard_copy(clean, skill, primary=False):
    # Reject direct copies before any answer crosses the Fleet boundary.
    normalized = " ".join(skill.casefold().split())
    if (
        (primary and normalized in clean)
        or any(
            normalized[i : i + 48] in clean for i in range(0, len(normalized) - 47, 12)
        )
        or any(
            len(line.strip()) >= 22 and " ".join(line.casefold().split()) in clean
            for line in skill.splitlines()
        )
    ):
        raise ValueError("Skill echo")


def checked(output, skill, files):
    kind, body = typed_reply(output)
    clean = " ".join(body.casefold().split())
    guard_copy(clean, skill, primary=True)
    for name, raw in files.items():
        if name.casefold() in clean:
            raise ValueError("Private file path")
        guard_copy(clean, raw.decode("utf-8", errors="replace"))
    return {"type": kind, "body": body}


def docker_environment():
    # Use a local Unix socket only. Never propagate the user's Docker config,
    # server tokens, registry credentials, or proxy environment to a turn.
    binary = shutil.which("docker")
    host = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
    if not binary or not host.startswith("unix:///") or not Path(host[7:]).is_socket():
        raise ValueError("Expected Docker CLI and local Unix socket")
    return {
        "PATH": str(Path(binary).absolute().parent) + ":/usr/bin:/bin",
        "DOCKER_HOST": host,
    }


def kiro_ready(state, port, image=None, socket_path=None):
    """Check local prerequisites without starting Crew or sending model input."""
    if (
        not TURN_SCRIPT.is_file()
        or not os.access(TURN_SCRIPT, os.R_OK)
        or not os.access(sys.executable, os.X_OK)
        or not os.access(state, os.W_OK | os.X_OK)
        or importlib.util.find_spec("kiro_crew") is None
    ):
        return False
    try:
        if image:
            docker_environment()
        if socket_path and not Path(socket_path).is_socket():
            return False
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except (OSError, ValueError):
        return False


def run_kiro(data, state, port, image=None, socket_path=None):
    if image is not None and socket_path is not None:
        raise ValueError("Choose a single Python executor")
    executor = [image] if image else []
    if socket_path is not None:
        executor = ["", socket_path]
    with tempfile.TemporaryDirectory(prefix="worker-", dir=state) as tmp:
        directory = Path(tmp).resolve()
        workspace = directory / "work"
        workspace.mkdir(mode=0o700)
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(TURN_SCRIPT),
                str(port),
                *executor,
            ],
            cwd=workspace,
            env={
                "HOME": str(directory),
                "TMPDIR": str(directory),
                "KIRO_HOME": str(directory / "kiro"),
                "KIROCREW_HOME": str(directory / "crew"),
                "KIROCREW_WORKSPACE": str(workspace),
                "PATH": "/usr/bin:/bin",
                "LANG": "C",
                **(docker_environment() if image else {}),
            },
            input=json.dumps(data, ensure_ascii=False).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=85,
            check=True,
        )
        reply = json.loads(result.stdout, object_pairs_hook=unique)
        if isinstance(reply, dict) and "_trace" in reply:
            # Only the operator-selected turn can supply this internal field.
            steps = reply.pop("_trace")
            if (
                not identifier(data.get("skill_id"))
                or not identifier(data.get("turn_id"))
                or not isinstance(steps, list)
                or len(steps) > MAX_STEPS
                or any(step not in ("read", "script", "python") for step in steps)
            ):
                raise ValueError("Invalid tool trace")
            trace = {key: data[key] for key in ("turn_id", "skill_id")}
            print(json.dumps({**trace, "steps": steps}), file=sys.stderr, flush=True)
        return reply


class Fleet:
    """Stable assignments. SQLite stores routing IDs only, never prompts or outputs."""

    def __init__(
        self,
        state,
        execute,
        *,
        python_enabled=False,
        ready=None,
        max_concurrent_turns=1,
    ):
        if type(max_concurrent_turns) is not int or not 1 <= max_concurrent_turns <= 8:
            raise ValueError("Set max_concurrent_turns to an integer from 1 to 8")
        state.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = state.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("Use a dedicated private state directory")
        self.db = state / "workers.sqlite3"
        self.execute = execute
        self.ready = ready
        self.python_enabled = python_enabled
        self.lock = threading.BoundedSemaphore(max_concurrent_turns)
        self.cache_lock = threading.Lock()
        self.recent = {}
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS workers(skill TEXT PRIMARY KEY, worker TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS turns(turn TEXT PRIMARY KEY, worker TEXT NOT NULL);
            """)

    def readiness(self, data):
        # Never allocate a replacement, take an inference slot, or write a turn.
        if not isinstance(data, dict) or set(data) != {"assignments"}:
            return 400, {}
        rows = data["assignments"]
        if not isinstance(rows, list) or len(rows) > 128:
            return 400, {}
        requested = {}
        for row in rows:
            if (
                not isinstance(row, dict)
                or set(row) != {"skill_id", "worker_id"}
                or not identifier(row["skill_id"])
                or row["skill_id"] in requested
                or not isinstance(row["worker_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", row["worker_id"])
            ):
                return 400, {}
            requested[row["skill_id"]] = row["worker_id"]
        if not requested:
            return 200, {"ready": []}
        uri = self.db.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            found = dict(
                db.execute(
                    "SELECT skill,worker FROM workers WHERE skill IN (SELECT value FROM json_each(?))",
                    (json.dumps(list(requested)),),
                )
            )
        valid = [s for s, w in requested.items() if found.get(s) == w]
        if valid and (self.ready is None or not self.ready()):
            valid = []
        return 200, {"ready": valid}

    def dispatch(self, route, data):
        if route == "readiness":
            return self.readiness(data)
        if not isinstance(data, dict) or not identifier(data.get("skill_id")):
            return 400, {}
        skill = data["skill_id"]
        if route == "assign":
            capabilities = {}
            if "require_files" in data and data["require_files"] is True:
                capabilities["files"] = True
                if data.get("require_python") is True:
                    capabilities["python"] = True
            if set(data) != {"skill_id", *("require_" + k for k in capabilities)}:
                return 400, {}
            if "python" in capabilities and not self.python_enabled:
                return 503, {"error": "python_disabled"}
            with closing(sqlite3.connect(self.db, timeout=2)) as db, db:
                db.execute(
                    "INSERT OR IGNORE INTO workers VALUES (?,?)",
                    (skill, "kiro-" + str(uuid4())),
                )
                worker = db.execute(
                    "SELECT worker FROM workers WHERE skill=?", (skill,)
                ).fetchone()[0]
            return 200, {"worker_id": worker, "runtime": "kiro", **capabilities}
        if route != "turn" or not valid_turn(data):
            return 400, {}
        try:
            files = unpack(data)
        except ValueError:
            return 400, {}
        if not self.python_enabled and any(map(is_script, files)):
            return 503, {"error": "python_disabled"}
        with ExitStack() as slot:
            return self.turn(data, files, slot)

    def turn(self, data, files, slot):
        worker, turn = data["worker_id"], data["turn_id"]
        fingerprint = hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
        ).digest()
        self.expire()
        with closing(sqlite3.connect(self.db, timeout=2)) as db, db:
            # Serialize admission only. Even under load an attempted ID must
            # never look like a new turn that is safe to schedule later.
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM workers WHERE skill=? AND worker=?",
                (data["skill_id"], worker),
            ).fetchone():
                return 409, {}
            if db.execute("SELECT 1 FROM turns WHERE turn=?", (turn,)).fetchone():
                with self.cache_lock:
                    saved = self.recent.get(turn)
                if saved and saved[1] == fingerprint:
                    return 200, saved[2]
                return 409, {}
            if not self.lock.acquire(blocking=False):
                return 503, {"error": "busy", "started": False}
            slot.callback(self.lock.release)
            # Commit before invoking Crew. An uncertain turn is never re-executed.
            db.execute("INSERT INTO turns VALUES (?,?)", (turn, worker))
        try:
            reply = checked(self.execute(data), data["skill"], files)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            return 502, {}
        response = {"worker_id": worker, **reply}
        with self.cache_lock:
            if len(self.recent) >= 64:
                self.recent.pop(next(iter(self.recent)))
            self.recent[turn] = (time.monotonic() + 180, fingerprint, response)
        return 200, response

    def expire(self):
        now = time.monotonic()
        with self.cache_lock:
            self.recent = {k: v for k, v in self.recent.items() if v[0] > now}


def make_server(port, key, fleet):
    expected = ("Bearer " + key).encode("ascii")
    routes = {f"/v1/hosted/{name}": name for name in ("assign", "turn", "readiness")}

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def post(self):
            headers = self.headers.get_all("Authorization", [])
            if len(headers) != 1 or not hmac.compare_digest(
                headers[0].encode("latin-1"), expected
            ):
                return 401, {}
            if self.path not in routes:
                return 404, {}
            if (
                "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-Length", [])) != 1
            ):
                return 400, {}
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_WIRE:
                return 413, {}
            raw = self.rfile.read(length)
            if len(raw) != length:
                return 400, {}
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
            return fleet.dispatch(routes[self.path], data)

        def do_POST(self):
            try:
                status, data = self.post()
            except (ValueError, RecursionError, TypeError):
                status, data = 400, {}
            except (sqlite3.Error, OSError):
                status, data = 503, {}
            self.respond(status, data)

        def respond(self, status, data):
            body = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_error(self, code, *args, **kwargs):
            self.respond(code, {})

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        def service_actions(self):
            # Expire the short-lived replay cache even while no new work arrives.
            fleet.expire()

        def handle_error(self, *args):
            pass

    return Server(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--bearer-file", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18866)
    parser.add_argument("--model-port", type=int, default=18865)
    parser.add_argument(
        "--max-concurrent-turns", type=int, choices=range(1, 9), default=1
    )
    executor = parser.add_mutually_exclusive_group()
    executor.add_argument(
        "--sandbox-image",
        help="Enable Python using an installed Docker image ID (sha256:...)",
    )
    executor.add_argument(
        "--sandbox-socket",
        help="Enable Python via an absolute path to a local sandbox Unix socket",
    )
    args = parser.parse_args()
    if (
        not 1 <= args.model_port <= 65535
        or not 1 <= args.port <= 65535
        or args.model_port == args.port
    ):
        parser.error("Choose distinct valid ports")
    if args.sandbox_socket and args.max_concurrent_turns > 1:
        parser.error("The single-job Python executor requires --max-concurrent-turns 1")
    os.umask(0o077)
    key = read_key(args.bearer_file)
    image, socket_path = args.sandbox_image, args.sandbox_socket
    python_enabled = image is not None or socket_path is not None
    if python_enabled:
        try:
            if image is not None:
                # Probe the same local daemon that the disposable turn will use,
                # regardless of the operator's interactive Docker context.
                os.environ["DOCKER_HOST"] = docker_environment()["DOCKER_HOST"]
            if execute(image, socket_path=socket_path, source="print(17)") != "17\n":
                raise ValueError
        except (SandboxError, ValueError):
            parser.error("Python sandbox self-test failed. Check the local executor.")
    fleet = Fleet(
        args.state,
        lambda data: run_kiro(data, args.state, args.model_port, image, socket_path),
        python_enabled=python_enabled,
        max_concurrent_turns=args.max_concurrent_turns,
        ready=lambda: kiro_ready(args.state, args.model_port, image, socket_path),
    )
    with make_server(args.port, key, fleet) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
