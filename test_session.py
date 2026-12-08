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
