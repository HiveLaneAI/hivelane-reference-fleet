import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from hivelane_worker.receiver import connect, enqueue, initialize, receiver
from hivelane_worker.runtime import process_wake


class Inbox:
    base_url = "http://localhost"

    def __init__(self):
        self.requests = []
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

    def call(self, path, body=None):
        self.requests.append(path)
        if path == "reply":
            if not self.online:
                raise ConnectionError()
            self.replies.append(body)
            return {"received": True}
        if path == "inbox":
            assert body == {"after": 0, "limit": 1}
            return {"messages": [self.message]}
        if path == "history":
            assert body == {"conversation_id": "thread", "after": 0, "limit": 100}
            return {"messages": [self.message]}
        raise AssertionError(path)


class WebhookWorker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "events.sqlite3"
        self.api = Inbox()
        self.event = {
            "type": "message.created",
            "request_id": "event",
            "conversation_id": "thread",
            "message_id": 1,
        }
        initialize(self.path, self.api.base_url, "worker")

    def test_only_authenticated_wake_triggers_model_and_retries_do_not_repeat_it(self):
        key = "x" * 40
        with receiver(("127.0.0.1", 0), key, self.path, threading.Event()) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:

                def send(key):
                    request = Request(
                        f"http://127.0.0.1:{server.server_port}/webhook",
                        data=json.dumps(self.event).encode(),
                        headers={"Authorization": "Bearer " + key},
                    )
                    with urlopen(request) as response:
                        return response.status

                with closing(connect(self.path)) as db:
                    with self.assertRaises(HTTPError) as denied:
                        send("wrong")
                    self.assertEqual(denied.exception.code, 401)
                    self.assertFalse(
                        process_wake(self.api, "worker", db, None, self.fail)
                    )
                    self.assertEqual(self.api.requests, [])
                    self.assertEqual(send(key), 200)
                    self.api.online = False
                    self.assertTrue(
                        process_wake(
                            self.api, "worker", db, None, lambda *_: "4 shifts"
                        )
                    )
                    self.assertEqual(send(key), 200)
                    self.api.online = True
                    with db:
                        db.execute("UPDATE wakes SET due=0")
                    process_wake(self.api, "worker", db, None, self.fail)
                    self.assertEqual(send(key), 200)
                    self.assertFalse(
                        process_wake(self.api, "worker", db, None, self.fail)
                    )
                    self.assertEqual(
                        self.api.replies,
                        [{"request_id": "event", "result": "4 shifts"}],
                    )
            finally:
                server.shutdown()
                thread.join()

    def test_mismatch_and_result_notifications_do_not_invoke_model(self):
        self.assertEqual(
            enqueue(self.path, self.event | {"conversation_id": "other"}), 200
        )
        self.assertEqual(enqueue(self.path, self.event), 409)
        with closing(connect(self.path)) as db:
            process_wake(self.api, "worker", db, None, self.fail)
            self.api.message.update(request_id="result", requires_response=False)
            enqueue(self.path, self.event | {"request_id": "result"})
            process_wake(self.api, "worker", db, None, self.fail)
        self.assertEqual(self.api.replies, [])

    def test_uncertain_model_call_is_held_for_review_after_restart(self):
        enqueue(self.path, self.event)

        def interrupted(*_):
            raise TimeoutError()

        with closing(connect(self.path)) as db:
            process_wake(self.api, "worker", db, None, interrupted)
        initialize(self.path, self.api.base_url, "worker")
        with closing(connect(self.path)) as db:
            self.assertFalse(process_wake(self.api, "worker", db, None, self.fail))
            self.assertEqual(
                db.execute("SELECT state FROM wakes").fetchone()[0], "review"
            )
        with self.assertRaisesRegex(RuntimeError, "separate state"):
            initialize(self.path, self.api.base_url, "another-agent")
