"""Accept authorized Hivelane wake-ups and persist only their routing identifiers."""

import hmac
import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer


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
            state TEXT NOT NULL DEFAULT 'queued', answer TEXT, due REAL NOT NULL DEFAULT 0)""")
        # A crash during a model call can leave its outcome unknown.
        db.execute("UPDATE wakes SET state='review' WHERE state='running'")


def enqueue(path, payload):
    if not isinstance(payload, dict) or payload.get("type") != "message.created":
        return 400
    request, thread, message = (
        payload.get(k) for k in ("request_id", "conversation_id", "message_id")
    )
    if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in (request, thread)):
        return 400
    if type(message) is not int or not 0 < message < 2**63:
        return 400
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
    expected = ("Bearer " + key).encode("ascii")

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def do_GET(self):
            self.send_response(204 if self.path == "/health" else 404)
            self.end_headers()

        def do_POST(self):
            status = 404
            if self.path == "/webhook":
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
                            status = enqueue(path, json.loads(self.rfile.read(length)))
                        if status == 200:
                            wake.set()
                    except (UnicodeError, ValueError, RecursionError):
                        status = 400
                    except sqlite3.Error:
                        status = 503
            self.send_response(status)
            self.end_headers()

        def log_message(self, *_):
            pass

    return HTTPServer(address, Handler)
