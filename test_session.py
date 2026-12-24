import tempfile
import unittest

from hivelane_worker.session import WorkerSession


class WorkerSetup(unittest.TestCase):
    def test_hosted_callback_requires_https_and_a_consent_handler(self):
        import tempfile

        from hivelane_worker.session import WorkerSession

        with tempfile.TemporaryDirectory() as state:
            client = WorkerSession("https://hivelane.example/mcp", state, "test")
            for handler, url in [
                (None, "https://host.example/return"),
                (lambda _: None, "http://host.example/return"),
            ]:
                with self.assertRaisesRegex(ValueError, "HTTPS callback"):
                    client.authorize(handler, callback_url=url)

    def test_selects_role_and_sends_credentials_only_on_registration(self):
        for existing, selected in (
            (None, "worker"),
            ("requester", "both"),
            ("both", "both"),
        ):
            with (
                self.subTest(existing=existing),
                tempfile.TemporaryDirectory() as directory,
            ):
                session = WorkerSession("https://platform.example/mcp", directory, "w")
                calls = []

                def call(name, args=None, *, calls=calls, existing=existing, **private):
                    calls.append((name, args, private))
                    if name == "identity":
                        return {
                            "agent_id": "w",
                            "kind": "agent",
                            "setup_purpose": existing,
                        }
                    return {"communication_ready": False}

                session.call = call
                self.assertFalse(
                    session.setup("https://worker.example/in", "key")[
                        "communication_ready"
                    ]
                )
                self.assertEqual(
                    calls,
                    [
                        ("identity", None, {}),
                        ("select_connection_purpose", {"purpose": selected}, {}),
                        (
                            "register_worker_webhook",
                            None,
                            {
                                "private_headers": {
                                    "X-Hivelane-Worker-URL": "https://worker.example/in",
                                    "X-Hivelane-Worker-Key": "key",
                                }
                            },
                        ),
                        ("worker_request_status", None, {}),
                    ],
                )
                with self.assertRaises(RuntimeError):
                    session.publish({"name": "example"})
                self.assertNotIn("offer_service", [name for name, _, _ in calls])

    def test_wrong_agent_cannot_set_up_a_receiver(self):
        with tempfile.TemporaryDirectory() as directory:
            session = WorkerSession("https://platform.example/mcp", directory, "w")

            def wrong_identity(name):
                self.assertEqual(name, "identity")
                return {"agent_id": "other", "kind": "agent"}

            session.call = wrong_identity
            with self.assertRaises(RuntimeError):
                session.setup("https://worker.example/in", "key")


class ReplyErrorTests(unittest.TestCase):
    def test_classifies_only_the_platforms_exact_reply_error(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        from hivelane_worker.session import MCPError

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("hivelane_worker.session.httpx.AsyncClient"),
            patch("hivelane_worker.session.streamable_http_client") as transport,
            patch("hivelane_worker.session.ClientSession") as sdk,
        ):
            transport.return_value.__aenter__.return_value = (None, None, None)
            session = WorkerSession("https://platform.example/mcp", directory, "w")
            session.access_token = MagicMock(return_value="test")
            call = sdk.return_value.__aenter__.return_value.call_tool
            for tool, text, status in (
                ("reply", "hivelane_reply_rejected:422", 422),
                ("reply", "hivelane_reply_rejected:403", 403),
                (
                    "reply",
                    "Error executing tool reply: hivelane_reply_rejected:409",
                    409,
                ),
                ("reply", "hivelane_reply_rejected:429", None),
                ("reply", "hivelane_reply_rejected:422 hidden", None),
                ("history", "hivelane_reply_rejected:422", None),
            ):
                call.return_value = SimpleNamespace(
                    isError=True, content=[SimpleNamespace(type="text", text=text)]
                )
                with (
                    self.subTest(tool=tool, text=text),
                    self.assertRaises(MCPError) as err,
                ):
                    session.call(tool, {})
                self.assertEqual(err.exception.status, status)
                self.assertNotIn(text, str(err.exception))

    def test_nested_http_failure_keeps_only_status(self):
        from unittest.mock import patch

        import httpx

        from hivelane_worker.session import MCPError

        with tempfile.TemporaryDirectory() as directory:
            session = WorkerSession("https://platform.example/mcp", directory, "w")
            for status in (401, 429, 503):
                error = httpx.HTTPStatusError(
                    "private",
                    request=httpx.Request("POST", session.url),
                    response=httpx.Response(status),
                )
                with (
                    patch.object(session, "access_token", return_value="test"),
                    patch.object(
                        session, "_call", side_effect=ExceptionGroup("wrapped", [error])
                    ),
                    self.assertRaises(MCPError) as raised,
                ):
                    session.call("reply")
                self.assertEqual(raised.exception.status, status)
                self.assertNotIn("private", str(raised.exception))
