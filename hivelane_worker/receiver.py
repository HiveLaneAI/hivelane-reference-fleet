"""Accept authorized Hivelane wake-ups and persist only their routing identifiers."""

import hmac
import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import ThreadingUnixStreamServer


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def initialize(path, origin, agent):
    with closing(connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), origin TEXT, agent TEXT)"
        )
        db.execute("INSERT OR IGNORE INTO identity VALUES (1,?,?)", (origin, agent))
        if tuple(db.execute("SELECT origin,agent FROM identity").fetchone()) != (
            origin,
            agent,
        ):
            raise RuntimeError(
                "Use a separate state directory for each Platform and Worker"
            )
        db.execute("""CREATE TABLE IF NOT EXISTS wakes (
            request_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, message_id INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', answer TEXT, due REAL NOT NULL DEFAULT 0,
            answer_kind TEXT, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(wakes)")}
        if "answer_kind" not in columns:
            # Do not reinterpret saved replies as billable results.
            db.execute("ALTER TABLE wakes ADD COLUMN answer_kind TEXT")
        if "attempts" not in columns:
            db.execute(
                "ALTER TABLE wakes ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "last_error" not in columns:
            db.execute("ALTER TABLE wakes ADD COLUMN last_error TEXT")
        # A crash during a model call can leave its outcome unknown.
        db.execute(
            "UPDATE wakes SET state='interrupted',due=0,attempts=0 WHERE state='running'"
        )


def routing_ids(payload):
    if not isinstance(payload, dict) or payload.get("type") != "message.created":
        return None
    request, thread, message = (
        payload.get(k) for k in ("request_id", "conversation_id", "message_id")
    )
    if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in (request, thread)):
        return None
    if type(message) is not int or not 0 < message < 2**63:
        return None
    return request, thread, message


def enqueue(path, payload):
    ids = routing_ids(payload)
    if ids is None:
        return 400
    request, thread, message = ids
    with closing(connect(path)) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO wakes(request_id,conversation_id,message_id) VALUES(?,?,?)",
            (request, thread, message),
        )
        row = db.execute(
            "SELECT conversation_id,message_id FROM wakes WHERE request_id=?",
            (request,),
        ).fetchone()
        return 200 if tuple(row) == (thread, message) else 409


def receiver(address, key, path, wake):
    def accept(payload):
        status = enqueue(path, payload)
        if status == 200:
            wake.set()
        return status

    return routed_receiver(address, {"/webhook": (key, accept)})


def routed_receiver(address, routes):
    """Each exact path authenticates one Worker before dispatching its wake."""
    endpoints = {
        path: (("Bearer " + key).encode("ascii"), fn)
        for path, (key, fn) in routes.items()
    }

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self):
            self.send_response(204 if self.path == "/health" else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            status = 404
            if self.path in endpoints:
                expected, accept = endpoints[self.path]
                values = self.headers.get_all("Authorization", [])
                if len(values) != 1 or not hmac.compare_digest(
                    values[0].encode("latin-1"), expected
                ):
                    status = 401
                else:
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        if not 0 < length <= 256 * 1024:
                            status = 413
                        else:
                            status = accept(json.loads(self.rfile.read(length)))
                    except (UnicodeError, ValueError, RecursionError):
                        status = 400
                    except sqlite3.Error:
                        status = 503
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    if isinstance(address, str):
        return ThreadingUnixStreamServer(address, Handler)
    return ThreadingHTTPServer(address, Handler)
