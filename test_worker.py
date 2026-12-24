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
        self.progress = []
        self.fail_report = False
        self.message = {
            "id": 1,
            "request_id": "event",
            "conversation_id": "thread",
            "sender_id": "buyer",
            "text": "17 tickets at 5/shift",
            "requires_response": True,
            "delivery_status": "accepted",
            "execution_status": "unreported",
        }

    def call(self, path, body=None):
        self.requests.append(path)
        if path == "report_progress":
            self.progress.append(body)
            if self.fail_report and body["status"] == "failed":
                raise ConnectionError()
            return {"execution_status": body["status"]}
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
                            self.api,
                            "worker",
                            db,
                            None,
                            lambda *_: {"type": "delivery", "body": "4 shifts"},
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
                        self.api.progress,
                        [{"request_id": "event", "status": "running"}],
                    )
                    self.assertEqual(
                        self.api.replies,
                        [
                            {
                                "request_id": "event",
                                "result": "4 shifts",
                                "kind": "delivery",
                            }
                        ],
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
        self.assertEqual(self.api.progress, [])

    def test_context_failure_reports_only_a_code_and_does_not_start_work(self):
        enqueue(self.path, self.event)
        self.api.message["text"] = "sensitive" * 9000
        with closing(connect(self.path)) as db:
            self.assertTrue(process_wake(self.api, "worker", db, None, self.fail))
            self.assertFalse(process_wake(self.api, "worker", db, None, self.fail))
        self.assertEqual(
            self.api.progress,
            [{"request_id": "event", "status": "failed", "reason": "context_error"}],
        )

    def test_worker_can_answer_when_platform_does_not_expose_progress(self):
        del self.api.message["execution_status"]
        enqueue(self.path, self.event)
        with closing(connect(self.path)) as db:
            process_wake(
                self.api,
                "worker",
                db,
                None,
                lambda *_: {"type": "question", "body": "How many tickets?"},
            )
        self.assertEqual(self.api.progress, [])
        self.assertEqual(
            self.api.replies,
            [
                {
                    "request_id": "event",
                    "result": "How many tickets?",
                    "kind": "question",
                }
            ],
        )

    def test_missing_kind_on_live_model_output_never_becomes_a_delivery(self):
        enqueue(self.path, self.event)
        with closing(connect(self.path)) as db:
            process_wake(self.api, "worker", db, None, lambda *_: "answer")
        self.assertEqual(self.api.replies, [])
        self.assertEqual(self.api.progress[-1]["reason"], "worker_error")

    def test_check_is_never_a_paid_reply(self):
        self.api.message["sender_id"] = "hivelane-connection-check"
        enqueue(self.path, self.event)
        with closing(connect(self.path)) as db:
            process_wake(
                self.api,
                "worker",
                db,
                None,
                lambda *_: {"type": "delivery", "body": "Ready."},
            )
        self.assertEqual(
            self.api.replies, [{"request_id": "event", "result": "Ready."}]
        )

    def test_migrate_legacy_answer_without_reclassifying_or_rerunning_it(self):
        with closing(connect(self.path)) as db, db:
            db.execute("DROP TABLE wakes")
            db.execute(
                "CREATE TABLE wakes(request_id TEXT PRIMARY KEY, conversation_id TEXT, message_id INTEGER, state TEXT, answer TEXT, due REAL)"
            )
            db.execute(
                "INSERT INTO wakes VALUES('event','thread',1,'answered','Old answer',0)"
            )
        initialize(self.path, self.api.base_url, "worker")
        with closing(connect(self.path)) as db:
            process_wake(self.api, "worker", db, None, self.fail)
        self.assertEqual(
            self.api.replies, [{"request_id": "event", "result": "Old answer"}]
        )

    def test_recovery_stops_reporting_when_an_operator_has_already_replied(self):
        enqueue(self.path, self.event)
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE wakes SET state='interrupted'")
            self.api.message.update(
                delivery_status="replied", execution_status="replied"
            )
            self.assertTrue(process_wake(self.api, "worker", db, None, self.fail))
            self.assertEqual(
                db.execute("SELECT state FROM wakes").fetchone()[0], "done"
            )
        self.assertEqual(self.api.progress, [])

    def test_failed_report_retries_only_the_status_after_restart(self):
        enqueue(self.path, self.event)

        def fail(*_):
            self.assertEqual(
                self.api.progress, [{"request_id": "event", "status": "running"}]
            )
            raise RuntimeError("private diagnostic")

        self.api.fail_report = True
        with closing(connect(self.path)) as db:
            process_wake(self.api, "worker", db, None, fail)
        initialize(self.path, self.api.base_url, "worker")
        self.api.fail_report = False
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE wakes SET due=0")
            self.assertTrue(process_wake(self.api, "worker", db, None, self.fail))
            self.assertFalse(process_wake(self.api, "worker", db, None, self.fail))
        self.assertEqual(
            self.api.progress[1:],
            [{"request_id": "event", "status": "failed", "reason": "worker_error"}] * 2,
        )
        self.assertFalse(self.api.replies)

    def test_restart_reports_interruption_without_restarting_model(self):
        enqueue(self.path, self.event)
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE wakes SET state='running'")
        initialize(self.path, self.api.base_url, "worker")
        with closing(connect(self.path)) as db:
            self.assertTrue(process_wake(self.api, "worker", db, None, self.fail))
            self.assertEqual(
                db.execute("SELECT state FROM wakes").fetchone()[0], "review"
            )
        self.assertEqual(
            self.api.progress,
            [{"request_id": "event", "status": "failed", "reason": "interrupted"}],
        )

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


class ReplyRecovery(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "events.sqlite3"
        self.api = Inbox()
        self.api.posts = []
        self.api.results = []
        self.turn = Mock(return_value={"type": "delivery", "body": "4 shifts"})
        call = self.api.call

        def respond(name, body):
            if name != "reply":
                return call(name, body)
            self.api.requests.append("reply")
            self.api.posts.append(body)
            result = self.api.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        self.api.call = respond
        initialize(self.path, self.api.base_url, "worker")
        self.event = {
            "type": "message.created",
            "request_id": "event",
            "conversation_id": "thread",
            "message_id": 1,
        }
        self.assertEqual(enqueue(self.path, self.event), 200)

    def step(self, expected=True):
        initialize(self.path, self.api.base_url, "worker")
        self.assertEqual(enqueue(self.path, self.event), 200)
        with closing(connect(self.path)) as db:
            with db:
                db.execute("UPDATE wakes SET due=0")
            self.assertEqual(
                process_wake(self.api, "worker", db, None, self.turn), expected
            )
            return dict(db.execute("SELECT * FROM wakes").fetchone())

    def test_definite_rejection_rechecks_before_releasing_and_never_resends(self):
        from hivelane_worker.session import MCPError

        self.api.results = [MCPError("reply", 422)]
        self.api.fail_report = True
        self.step()
        self.api.fail_report = False
        self.step()
        row = self.step(False)
        self.assertEqual(row["state"], "review")
        self.assertEqual((row["answer"], row["answer_kind"]), ("4 shifts", "delivery"))
        self.assertEqual(row["last_error"], "reply_422")
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.api.requests[-4:], ["inbox", "report_progress"] * 2)
        self.assertEqual(self.api.progress[-1]["reason"], "worker_error")
        self.turn.assert_called_once()

    def test_missing_ack_reconciles_completion_without_another_write(self):
        self.api.results = [None]
        self.step()
        self.api.message.update(delivery_status="replied")
        self.assertEqual(self.step()["state"], "done")
        self.step(False)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(self.api.requests[-1], "inbox")
        self.assertEqual(len(self.api.progress), 1)
        self.turn.assert_called_once()

    def test_retries_same_payload_with_finite_budget_despite_restarts(self):
        from hivelane_worker.session import MCPError

        self.api.results = [
            MCPError("reply", 429),
            MCPError("reply", 503),
            ConnectionError(),
        ]
        for code in ("reply_429", "reply_503", "reply_unconfirmed"):
            row = self.step()
            self.assertEqual(row["last_error"], code)
            self.assertGreater(row["due"], 0)
        self.assertEqual(self.step()["state"], "review")
        self.step(False)
        self.assertEqual(self.api.progress[-1]["status"], "failed")
        self.assertEqual(self.api.posts, [self.api.posts[0]] * 3)
        self.turn.assert_called_once()

    def test_permission_loss_requires_review_without_more_writes(self):
        from hivelane_worker.session import MCPError

        self.api.results = [MCPError("reply", 403)]
        row = self.step()
        self.assertEqual((row["state"], row["last_error"]), ("review", "reply_403"))
        self.step(False)
        self.assertEqual(len(self.api.progress), 1)

    def test_closed_request_and_retry_after_missing_ack_cannot_deliver(self):
        self.api.results = [{"received": False}]
        self.step()
        self.api.message.update(delivery_status="expired")
        row = self.step()
        self.assertEqual(row["state"], "review")
        self.step(False)
        self.assertEqual(len(self.api.posts), 1)
        self.assertEqual(len(self.api.progress), 1)

    def test_failed_status_reporting_is_bounded_as_well(self):
        from hivelane_worker.session import MCPError

        self.api.results = [MCPError("reply", 422)]
        self.api.fail_report = True
        for _ in range(3):
            self.step()
        row = self.step(False)
        self.assertEqual(row["state"], "review")
        self.assertEqual(
            [value["status"] for value in self.api.progress],
            ["running"] + ["failed"] * 3,
        )
        self.assertEqual(len(self.api.posts), 1)
        self.turn.assert_called_once()

    def test_missing_request_after_rejection_does_not_release_another_hold(self):
        from hivelane_worker.session import MCPError

        def cancel(name, body):
            if name == "reply":
                self.api.message.update(request_id="another", conversation_id="other")
                raise MCPError("reply", 409)
            return prior(name, body)

        prior = self.api.call
        self.api.call = cancel
        self.assertEqual(self.step()["state"], "review")
        self.step(False)
        self.assertEqual(len(self.api.progress), 1)
        self.turn.assert_called_once()
