import asyncio
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from hivelane_worker import owner_chat as owner
from hivelane_worker.owner import OwnerHost
from hivelane_worker.receiver import connect, enqueue, initialize
from hivelane_worker.runtime import process_wake


class OwnerSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.host = OwnerHost(
            self.path,
            "https://platform.example/mcp",
            "a",
            "https://receiver.example/crew",
        )
        self.purpose = None
        self.calls = []

        def remote(name, arguments=None, *, private_headers=None):
            self.calls.append((name, arguments, private_headers))
            if name == "identity":
                return {
                    "agent_id": "a",
                    "kind": "agent",
                    "username": "alice",
                    "setup_purpose": self.purpose,
                }
            if name == "select_connection_purpose":
                self.purpose = arguments["purpose"]
            return {"communication_ready": False}

        self.host.session.call = remote

    def test_contact_forwards_the_selected_service(self):
        server = owner.owner_tools(self.host, require_owner=Mock())
        args = {
            "session_id": "m",
            "invocation_id": "i",
            "recipient_agent_id": "b",
            "service_id": "specific",
            "subject": "Review",
            "initial_message": "Review my design",
            "client_request_id": "job",
        }
        asyncio.run(server.call_tool("contact", args))
        self.assertEqual(self.calls, [("contact", args, None)])
        del args["service_id"]
        with self.assertRaisesRegex(Exception, "service_id"):
            asyncio.run(server.call_tool("contact", args))
        self.assertEqual(len(self.calls), 1)

    def test_model_can_connect_only_to_bound_origin_and_only_during_owner_turn(self):
        self.host.session.authorize = Mock()
        server = owner.owner_tools(self.host)

        async def run():
            with self.assertRaisesRegex(Exception, "active owner turn"):
                await server.call_tool(
                    "connect_hivelane", {"url": self.host.session.url}
                )
            with owner.exclusive(self.path / "turn.lock"):
                with self.assertRaisesRegex(Exception, "operator-configured"):
                    await server.call_tool(
                        "connect_hivelane", {"url": "https://different.example/mcp"}
                    )
                self.host.session.authorize.assert_not_called()
                result = await server.call_tool(
                    "connect_hivelane", {"url": self.host.session.url}
                )
                self.assertIn("alice", str(result))
                self.host.session.authorize.assert_called_once()
                schemas = {
                    tool.name: tool.inputSchema for tool in await server.list_tools()
                }
                self.assertEqual(
                    set(schemas["configure_routines"]["properties"]), {"purpose"}
                )
                self.assertEqual(
                    set(schemas["connect_hivelane"]["properties"]), {"url"}
                )

        asyncio.run(run())

    def test_dashboard_guard_and_private_ingress_socket(self):
        import httpx

        guard = Mock(side_effect=ValueError("Owner chat required"))
        server = owner.owner_tools(self.host, require_owner=guard)
        with self.assertRaisesRegex(Exception, "Owner chat required"):
            asyncio.run(server.call_tool("routine_status", {}))
        guard.assert_called_once()
        socket = self.path / "hook.sock"
        with self.host.listen(socket, Mock()), httpx.Client(
            transport=httpx.HTTPTransport(uds=str(socket)), base_url="http://localhost"
        ) as client:
            self.assertEqual(client.get("/health").status_code, 204)
            self.assertEqual(client.post("/crew/requester").status_code, 401)

    def test_roles_have_separate_stable_private_credentials_and_upgrade(self):
        self.assertFalse(
            self.host.configure("requester")["routines"]["requester"]["ready"]
        )
        status = self.host.configure("worker")
        self.assertEqual(status["setup_purpose"], "both")
        self.assertFalse(status["routines"]["worker"]["ready"])
        worker, reply = [
            call for call in self.calls if call[0].startswith("register_")
        ][-2:]
        self.assertEqual(
            (worker[0], reply[0]), ("register_worker_webhook", "register_reply_webhook")
        )
        self.assertIsNone(worker[1])
        self.assertNotEqual(
            worker[2]["X-Hivelane-Worker-Key"], reply[2]["X-Hivelane-Reply-Key"]
        )
        self.assertTrue(reply[2]["X-Hivelane-Reply-URL"].endswith("/requester"))
        self.assertTrue(worker[2]["X-Hivelane-Worker-URL"].endswith("/worker"))
        self.assertNotIn("Key", json.dumps(status))
        reopened = OwnerHost(self.path, self.host.session.url, "a", self.host.base)
        self.assertEqual(self.host.keys, reopened.keys)
        with self.assertRaises(ValueError):
            OwnerHost(self.path, self.host.session.url, "b", self.host.base)

    def test_verified_status_must_belong_to_this_receiver(self):
        self.purpose = "requester"
        original = self.host.session.call
        delivery = {"state": "verified", "started_at": 100}

        def remote(name, *args, **kwargs):
            if name == "reply_notification_status":
                return {
                    "communication_ready": True,
                    "can_configure": True,
                    "delivery": delivery,
                }
            return original(name, *args, **kwargs)

        self.host.session.call = remote
        self.assertFalse(self.host.status()["routines"]["requester"]["ready"])
        self.assertTrue(
            self.host.configure("requester")["routines"]["requester"]["ready"]
        )
        self.assertTrue(self.host.status()["routines"]["requester"]["ready"])
        delivery["started_at"] += 10
        self.assertFalse(self.host.status()["routines"]["requester"]["ready"])

    def test_reply_wakes_owner_and_never_enters_worker_or_setup_tools(self):
        path = self.host.database("requester")
        initialize(path, self.host.session.url, "a")
        event = {
            "type": "message.created",
            "message_id": 3,
            "request_id": "r",
            "conversation_id": "c",
        }
        message = {
            "id": 3,
            "request_id": "r",
            "conversation_id": "c",
            "requires_response": False,
            "sender_id": "peer",
            "text": "711",
            "in_reply_to_message_id": 2,
        }
        self.host.session.call = Mock(return_value={"messages": [message]})
        turn = Mock(side_effect=AssertionError("Unexpected Worker turn"))
        with closing(connect(path)) as db:
            self.assertEqual(enqueue(path, event), 200)
            self.assertTrue(
                process_wake(
                    self.host.session, "a", db, self.path, turn, reply_routine=True
                )
            )
            self.assertEqual(self.host.next_notification()["answer"], "711")
            self.host.acknowledge("r")
            self.assertEqual(enqueue(path, event), 200)
            self.assertFalse(
                process_wake(
                    self.host.session, "a", db, self.path, turn, reply_routine=True
                )
            )
            self.assertIsNone(self.host.next_notification())
            turn.assert_not_called()
