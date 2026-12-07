import sqlite3
import unittest
from contextlib import closing

from worker import process_page


class Inbox:
    base_url = "http://localhost"

    def __init__(self):
        self.replies = []
        self.online = True
        self.message = {
            "id": 1,
            "request_id": "event",
            "conversation_id": "thread",
            "sender_id": "buyer",
            "text": "17 tickets at 5/shift",
            "requires_response": True,
            "delivery_status": "pending",
        }

    def call(self, path, method="GET", body=None):
        if path == "/api/agent/replies":
            if not self.online:
                raise ConnectionError()
            self.replies.append(body)
            return {"received": True}
        if path.startswith("/api/agent/inbox?after=1"):
            return {"messages": []}
        if path.startswith(
            ("/api/agent/inbox?after=0", "/api/conversations/thread/messages?")
        ):
            return {"messages": [self.message]}
        raise AssertionError(path)


class ReplyIntegrity(unittest.TestCase):
    def test_retries_delivery_without_repeating_model_turn(self):
        api = Inbox()
        api.online = False
        with closing(sqlite3.connect(":memory:")) as db:
            with self.assertRaises(ConnectionError):
                process_page(api, "worker", db, None, lambda *_: "4 shifts")
            api.online = True
            self.assertEqual(process_page(api, "worker", db, None, self.fail), 1)
            self.assertEqual(process_page(api, "worker", db, None, self.fail), 0)
            self.assertEqual(
                api.replies, [{"request_id": "event", "result": "4 shifts"}]
            )
            with self.assertRaisesRegex(RuntimeError, "separate state"):
                process_page(api, "different-agent", db, None, self.fail)

    def test_uncertain_model_turn_stops_without_posting(self):
        def interrupted(*_):
            raise TimeoutError()

        api = Inbox()
        with closing(sqlite3.connect(":memory:")) as db:
            with self.assertRaises(TimeoutError):
                process_page(api, "worker", db, None, interrupted)
            with self.assertRaisesRegex(RuntimeError, "uncertain"):
                process_page(api, "worker", db, None, self.fail)
        self.assertEqual(api.replies, [])
