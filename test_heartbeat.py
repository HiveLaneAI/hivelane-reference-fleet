"""No network outside loopback, owner credentials or model calls."""

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.request import Request, urlopen

from hivelane_worker.heartbeat import WorkerHeartbeat
from hivelane_worker.owner import OwnerHost
from hivelane_worker.receiver import receiver
from hivelane_worker.runtime import process_wake, serve
from hivelane_worker.session import WorkerSession, write_private
from test_worker import Inbox

URL = "https://receiver.example/routing/worker"
KEY = "demo-secret-" * 4
READY = {
    "agent_id": "A",
    "communication_ready": True,
    "worker_heartbeat_available": True,
    "delivery": {"started_at": 100, "state": "verified"},
}
ACCEPTED = {"accepted": True, "expires_at": 7900, "interval_seconds": 3600}


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.client = Mock()
        self.client.agent_id = "A"
        self.client.call.return_value = ACCEPTED
        self.lease = WorkerHeartbeat(self.client, URL, KEY)

    def test_private_proof_only_on_heartbeats_with_a_fresh_timestamp(self):
        self.lease.observe(READY)
        with patch("hivelane_worker.heartbeat.time.time", side_effect=[700.1, 4300.9]):
            for now in [700, 4300]:
                self.assertEqual(self.lease.renew(), 3600)
                self.client.call.assert_called_with(
                    "worker_heartbeat",
                    {"sent_at": now},
                    private_headers={
                        "X-Hivelane-Worker-URL": URL,
                        "X-Hivelane-Worker-Key": KEY,
                    },
                )
        self.assertEqual(self.client.call.call_count, 2)

    def test_must_have_verified_supported_worker_route(self):
        for status in [
            {"communication_ready": True},
            {**READY, "agent_id": "other"},
            {**READY, "communication_ready": False},
            {**READY, "worker_heartbeat_available": False},
            {**READY, "delivery": {"mode": "events"}},
        ]:
            with self.subTest(status=status):
                self.lease.observe(READY)
                self.lease.observe(status)
                self.assertFalse(self.lease.ready.is_set())
                self.lease.renew()
                self.client.call.assert_not_called()

    def test_server_cadence_is_bounded_and_failures_back_off(self):
        self.lease.observe(READY)
        for suggested, expected in [
            (1, 1),
            (30, 30),
            (60, 60),
            (61, 61),
            (3599, 3599),
            (3600, 3600),
            (3601, 3600),
            (0, 3600),
            (-3, 3600),
            (True, 3600),
            ("3", 3600),
        ]:
            self.client.call.return_value = {**ACCEPTED, "interval_seconds": suggested}
            self.assertEqual(self.lease.renew(), expected)
        for cadence in (10, 60, 3600):
            self.client.call.return_value = {**ACCEPTED, "interval_seconds": cadence}
            self.assertEqual(self.lease.renew(), cadence)
            self.client.call.return_value = {"accepted": False, "interval_seconds": 1}
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.lease.renew(), min(cadence, 300))

    def test_owner_reverification_interrupts_hourly_wait_without_polling(self):
        sent = threading.Event()

        sleep = self.lease._interrupted.wait
        delays = []

        def wait(seconds):
            delays.append(seconds)
            sent.set()
            return sleep(seconds)

        waiting = threading.Event()
        wait_ready = self.lease.ready.wait

        def await_verification():
            waiting.set()
            return wait_ready()

        with (
            patch.object(self.lease.ready, "wait", await_verification),
            patch.object(self.lease._interrupted, "wait", wait),
            self.lease.listening(lambda: True),
        ):
            self.assertTrue(waiting.wait(2))
            self.lease.observe({})
            self.lease.observe(READY)
            self.assertTrue(sent.wait(2))
            sent.clear()
            self.lease.observe(READY)
            self.assertFalse(sent.wait(0.05))
            self.lease.observe({})
            self.lease.observe(READY)
            self.assertTrue(sent.wait(2))
        self.assertEqual(delays, [3600, 3600])
        self.assertEqual(
            [c.args[0] for c in self.client.call.call_args_list],
            ["worker_heartbeat", "worker_heartbeat"],
        )

    def test_hourly_heartbeat_refreshes_expired_grant_after_idle(self):
        session = WorkerSession("https://platform.example/mcp", self.directory, "A")
        lease = WorkerHeartbeat(session, URL, KEY)
        lease.observe(READY)
        session._call = AsyncMock(return_value=ACCEPTED)
        grant = {"access_token": "first", "refresh_token": "grant", "expires_in": 3600}
        with (
            patch("hivelane_worker.heartbeat.time") as clock,
            patch("hivelane_worker.session.time", clock),
            patch("hivelane_worker.session.httpx.Client") as client,
        ):
            post = client.return_value.__enter__.return_value.post
            post.return_value.json.return_value = {**grant, "access_token": "second"}
            clock.time.return_value = 700
            session.save("client", grant)
            self.assertEqual(lease.renew(), 3600)
            post.assert_not_called()
            clock.time.return_value += 3600
            self.assertEqual(lease.renew(), 3600)
            post.assert_called_once()
            self.assertEqual(
                post.call_args.kwargs["data"]["grant_type"], "refresh_token"
            )
        self.assertEqual(
            [c.args[:2] for c in session._call.await_args_list],
            [("first", "worker_heartbeat"), ("second", "worker_heartbeat")],
        )

    def test_listener_stop_and_transport_failure(self):
        signalled = threading.Event()
        retry = threading.Event()

        def call(*a, **kw):
            if not signalled.is_set():
                signalled.set()
                raise RuntimeError(KEY)
            self.lease.observe({})
            retry.set()
            return ACCEPTED

        self.client.call.side_effect = call
        log = io.StringIO()
        with (
            contextlib.redirect_stderr(log),
            patch("hivelane_worker.heartbeat.RETRY_SECONDS", 0.03),
        ):
            with self.lease.listening(lambda: True):
                self.lease.observe(READY)
                self.assertTrue(signalled.wait(2))
                self.assertTrue(retry.wait(2))
            self.assertNotIn(KEY, log.getvalue())
            self.assertFalse(self.lease.ready.is_set())
        self.assertEqual(
            [c.args[0] for c in self.client.call.call_args_list],
            ["worker_heartbeat", "worker_heartbeat"],
        )

    def test_no_renewals_when_receiver_stops(self):
        checked = threading.Event()

        def offline():
            checked.set()
            return False

        with self.lease.listening(offline):
            self.lease.observe(READY)
            self.assertTrue(checked.wait(2))
        self.client.call.assert_not_called()

    def test_standalone_setup_requires_linked_reply_before_renewing(self):
        remote = Inbox()
        remote.message["sender_id"] = "hivelane-connection-check"
        wake = {
            "type": "message.created",
            "request_id": "event",
            "conversation_id": "thread",
            "message_id": 1,
        }
        self.client.url = "https://platform.example/mcp"
        received = threading.Event()

        def listen(*args):
            server = receiver(*args)
            self.port = server.server_port
            return server

        def setup(url, key):
            request = Request(
                f"http://127.0.0.1:{self.port}/webhook",
                data=json.dumps(wake).encode(),
                headers={"Authorization": "Bearer " + key},
            )
            with urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 200)
            return {"communication_ready": False}

        checks = iter(
            [
                {
                    "communication_ready": False,
                    "worker_heartbeat_available": False,
                    "delivery": {"state": "accepted"},
                },
                READY,
            ]
        )

        def call(name, args=None, **kw):
            if name == "worker_request_status":
                self.assertEqual(
                    remote.replies,
                    [{"request_id": "event", "result": "Connection received."}],
                )
                return next(checks)
            if name == "worker_heartbeat":
                self.assertTrue(remote.replies)
                received.set()
                return ACCEPTED
            return remote.call(name, args)

        self.client.setup.side_effect = setup
        self.client.call.side_effect = call

        def drain(*args, **kw):
            if process_wake(*args, **kw):
                return True
            self.assertTrue(received.wait(3))
            raise KeyboardInterrupt

        with (
            patch.dict(os.environ, HIVELANE_WEBHOOK_KEY=KEY, HIVELANE_WEBHOOK_URL=URL),
            patch("hivelane_worker.runtime.receiver", side_effect=listen),
            patch("hivelane_worker.runtime.process_wake", side_effect=drain),
            self.assertRaises(KeyboardInterrupt),
        ):
            serve(self.client, "A", self.directory, 0, self.fail)
        self.client.setup.assert_called_once_with(URL, KEY)
        self.assertEqual(remote.requests.count("inbox"), 1)

    def test_standalone_startup_only_retries_the_worker_status(self):
        session = WorkerSession("https://platform.example/mcp", self.directory, "A")
        names = []
        received = threading.Event()

        def call(name, *args, **kwargs):
            names.append(name)
            if name == "identity":
                return {"kind": "agent", "agent_id": "A", "setup_purpose": "worker"}
            if name == "worker_request_status":
                if names.count(name) < 3:
                    raise OSError(KEY)
                return READY
            if name == "worker_heartbeat":
                received.set()
                return ACCEPTED
            return {}

        def stop_when_ready(*args, **kwargs):
            self.assertTrue(received.wait(2))
            raise KeyboardInterrupt

        session.call = call
        with (
            patch.dict(os.environ, HIVELANE_WEBHOOK_KEY=KEY, HIVELANE_WEBHOOK_URL=URL),
            patch("hivelane_worker.heartbeat.RETRY_SECONDS", 0.02),
            patch("hivelane_worker.runtime.process_wake", side_effect=stop_when_ready),
            self.assertRaises(KeyboardInterrupt),
        ):
            serve(session, "A", self.directory, 0, self.fail)
        self.assertEqual(
            names[:7],
            [
                "identity",
                "select_connection_purpose",
                "register_worker_webhook",
                "worker_request_status",
                "worker_request_status",
                "worker_request_status",
                "worker_heartbeat",
            ],
        )
        self.assertEqual(names.count("register_worker_webhook"), 1)

    def test_owner_startup_retries_network_errors_but_stops_on_old_or_changed_route(
        self,
    ):
        host = OwnerHost(
            self.directory,
            "https://platform.example/mcp",
            "A",
            "https://receiver.example/routing",
        )
        host.session.path.touch()
        write_private(self.directory / "worker-verification.json", 100)
        old = dict(READY)
        del old["worker_heartbeat_available"]

        def check(response):
            names = []
            checked = threading.Event()
            received = threading.Event()

            def call(name, *args, **kwargs):
                names.append(name)
                if name == "worker_heartbeat":
                    received.set()
                    return ACCEPTED
                if len(names) == 1:
                    raise RuntimeError(KEY)
                checked.set()
                return response

            host.session.call = call
            with (
                self.subTest(response=response),
                patch("hivelane_worker.heartbeat.RETRY_SECONDS", 0.02),
                host.listen(0, self.fail),
            ):
                self.assertTrue(checked.wait(2))
                self.assertEqual(received.wait(0.2), response == READY)
                self.assertEqual(names[:2], ["worker_request_status"] * 2)
                self.assertEqual(names.count("worker_request_status"), 2)
                self.assertLessEqual(
                    set(names), {"worker_request_status", "worker_heartbeat"}
                )

        for response in (old, {**READY, "delivery": {"started_at": 101}}, READY):
            check(response)

    def test_owner_startup_and_reconnect_require_local_worker_proof(self):
        host = OwnerHost(
            self.directory,
            "https://platform.example/mcp",
            "A",
            "https://receiver.example/routing",
        )
        received = threading.Event()

        def call(name, arguments=None, *, private_headers=None):
            if name == "identity":
                return {
                    "kind": "agent",
                    "username": "alice",
                    "agent_id": "A",
                    "setup_purpose": "both",
                }
            if name == "worker_heartbeat":
                self.assertEqual(
                    private_headers["X-Hivelane-Worker-Key"], host.keys["worker"]
                )
                self.assertEqual(private_headers["X-Hivelane-Worker-URL"], URL)
                received.set()
                return ACCEPTED
            if name in ("register_worker_webhook", "register_reply_webhook"):
                return {}
            self.assertIn(name, ("worker_request_status", "reply_notification_status"))
            return READY

        host.session.call = call
        host.session.path.touch()
        with host.listen(0, self.fail):
            host.status(registered=["requester"])
            self.assertFalse(received.is_set())
            write_private(self.directory / "worker-verification.json", 99)
            host.status()
            self.assertFalse(received.is_set())
            host.status(registered=["worker"])
            self.assertTrue(received.wait(2))
            received.clear()
            host.configure("worker")
            self.assertTrue(received.wait(2))
        received.clear()
        reopened = OwnerHost(
            self.directory,
            host.session.url,
            "A",
            host.base,
        )
        reopened.session.call = call
        with reopened.listen(0, self.fail):
            self.assertTrue(received.wait(2))
