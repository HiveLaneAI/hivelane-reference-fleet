"""Hosted bundle contract and Crew tool loop with local inference fixtures."""

import base64
import json
import os
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from hivelane_worker.hosted import Fleet, run_kiro
from hivelane_worker.hosted_tools import (
    MAX_STEPS,
    PAGE,
    SkillTools,
    exact_integer,
    generated_source,
)
from test_hosted import SKILL_ID, payload, running
from test_sandbox_socket import standalone


def encode(value):
    return base64.b64encode(value).decode()


REF = "references/table.csv"
SCRIPT = "scripts/total.py"
BUNDLE = {
    REF: encode(b"value\n1000\n"),
    "references/notes.md": encode(b"other private reference that should never be sent"),
    SCRIPT: encode(
        b"from pathlib import Path\nprint(sum(Path('assets/demo.bin').read_bytes()))"
    ),
    "assets/demo.bin": encode(bytes([1, 2, 255])),
}


class SkillRuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.execute = Mock(return_value={"type": "delivery", "body": "258"})
        self.fleet = Fleet(self.state, self.execute, python_enabled=True)
        self.assign = {
            "skill_id": SKILL_ID,
            "require_files": True,
            "require_python": True,
        }
        status, result = self.fleet.dispatch("assign", self.assign)
        self.assertEqual(status, 200)
        self.data = payload(result["worker_id"]) | {"files": BUNDLE}

    def test_capabilities_and_script_fail_closed(self):
        self.assertEqual(
            self.fleet.dispatch("assign", self.assign)[1],
            {
                "runtime": "kiro",
                "worker_id": self.data["worker_id"],
                "files": True,
                "python": True,
            },
        )
        plain = Fleet(self.state, self.execute)
        with plain.lock:
            disabled = (503, {"error": "python_disabled"})
            self.assertEqual(plain.dispatch("assign", self.assign), disabled)
            self.assertEqual(plain.dispatch("turn", self.data), disabled)
        self.execute.assert_not_called()
        self.assertEqual(
            plain.dispatch("assign", {"skill_id": SKILL_ID, "require_files": True})[1][
                "files"
            ],
            True,
        )
        self.assertEqual(
            plain.dispatch("assign", {"skill_id": SKILL_ID, "require_files": 1})[0], 400
        )

    def test_reject_malformed_files_before_execution(self):
        for files in (
            [],
            {},
            {"../notes.md": "QQ=="},
            {"scripts/../foo.py": "QQ=="},
            {"asset.py": "QQ=="},
            {"SKILL.md": "QQ=="},
            {"b/skill.md": "QQ=="},
            {"bad.md": "*"},
            {"bad.md": "/w=="},
            {"a.md": "QQ==", "A.md": "QQ=="},
            {"a.md": "QQ==", "a.md/b.md": "QQ=="},
            {"scripts/x.py": encode(b"A" * 262144)},
            {f"{i}.md": "QQ==" for i in range(32)},
        ):
            self.assertEqual(
                self.fleet.dispatch("turn", self.data | {"files": files})[0], 400
            )
        self.execute.assert_not_called()

    def test_reference_and_script_copy_guard_and_turn_binding(self):
        for path in ("references/notes.md", SCRIPT):
            self.execute.return_value["body"] = base64.b64decode(BUNDLE[path]).decode()
            self.assertEqual(
                self.fleet.dispatch("turn", self.data | {"turn_id": str(uuid4())})[0],
                502,
            )
        self.execute.return_value["body"] = "258"
        self.assertEqual(self.fleet.dispatch("turn", self.data)[0], 200)
        self.assertEqual(self.fleet.dispatch("turn", self.data)[0], 200)
        self.assertEqual(
            self.fleet.dispatch("turn", self.data | {"files": {REF: "QQ=="}})[0], 409
        )
        self.assertEqual(self.execute.call_count, 3)

    def infer(self, answers, image=None, files=BUNDLE, socket_path=None):
        self.prompts = []
        turns = []

        def respond(handler):
            query = json.loads(
                handler.rfile.read(int(handler.headers["Content-Length"]))
            )
            self.prompts.append(json.dumps(query))
            turns.append(handler.headers.get_all("X-Hivelane-Turn-Id"))
            reply = answers[len(self.prompts) - 1]
            result = {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(reply)},
                    }
                ]
            }
            handler.send_response(200)
            handler.end_headers()
            handler.wfile.write(json.dumps(result).encode())

        class Model(BaseHTTPRequestHandler):
            do_POST = respond

            def log_message(self, *args):
                pass

        with running(ThreadingHTTPServer(("127.0.0.1", 0), Model)) as port:
            self.execute.side_effect = lambda data: run_kiro(
                data, self.state, port, image, socket_path
            )
            result = self.fleet.dispatch("turn", self.data | {"files": files})
        self.assertEqual(turns, [[self.data["turn_id"]]] * len(self.prompts))
        self.assertNotIn(self.data["turn_id"], str(self.prompts))
        self.assertNotIn(self.data["turn_id"], str(result))
        return result

    def test_read_only_selected_reference_and_no_image(self):
        status, reply = self.infer(
            [
                {"type": "read", "path": REF},
                {"type": "delivery", "body": "The value is 1000."},
            ],
            files={k: v for k, v in BUNDLE.items() if k != SCRIPT},
        )
        self.assertEqual(status, 200)
        self.assertEqual(reply["body"], "The value is 1000.")
        self.assertNotIn("1000", self.prompts[0])
        self.assertIn("1000", self.prompts[1])
        self.assertNotIn("other private reference", str(self.prompts))
        self.assertNotIn("print(sum", str(self.prompts))
        self.assertNotIn("AQI/", str(self.prompts))

    def test_page_offsets_repeat_and_budget(self):
        tools = SkillTools(
            "Summarize", {REF: ("字" * PAGE + "next page").encode()}, None
        )
        first = {"type": "read", "path": REF}
        page = tools.invoke(first)
        self.assertEqual(page, {"text": "字" * PAGE, "next_offset": PAGE})
        self.assertEqual(tools.invoke(first | {"offset": PAGE}), {"text": "next page"})
        with self.assertRaises(ValueError):
            tools.invoke(first)
        for offset in range(1, MAX_STEPS - 1):
            tools.invoke(first | {"offset": offset})
        with self.assertRaises(ValueError):
            tools.invoke(first | {"offset": MAX_STEPS})
        for bad in (-1, False, 1.5, PAGE + 20):
            with self.assertRaises(ValueError):
                SkillTools("Summarize", {REF: b"hi"}, None).invoke(
                    first | {"offset": bad}
                )

    def test_empty_or_failed_execution_cannot_be_a_delivery(self):
        from unittest.mock import patch

        for outcome in ("", "\0", RuntimeError("failed")):
            tools = SkillTools("Summarize", {}, "test")
            with (
                patch("hivelane_worker.sandbox.execute", side_effect=[outcome]),
                self.assertRaises((ValueError, RuntimeError)),
            ):
                tools.invoke({"type": "python", "source": "pass"})

    def test_unlisted_paths_and_unconfigured_tools_cannot_deliver(self):
        for action in (
            {"type": "read", "path": "assets/demo.bin"},
            {"type": "read", "path": "../x"},
            {"type": "python", "source": "print(4)"},
            {"type": "read", "path": REF, "extra": "x"},
        ):
            self.data["turn_id"] = str(uuid4())
            status, _ = self.infer([action], files={REF: BUNDLE[REF]})
            self.assertEqual(status, 502)
            self.assertEqual(len(self.prompts), 1)

    @unittest.skipUnless(os.getenv("HIVELANE_TEST_PYTHON_IMAGE"), "requires Docker")
    def test_real_crew_script_and_generated_python(self):
        self.check_python_tools(image=os.environ["HIVELANE_TEST_PYTHON_IMAGE"])

    @unittest.skipUnless(os.getenv("HIVELANE_TEST_PYTHON_IMAGE"), "requires Docker")
    def test_real_crew_script_and_generated_python_via_socket(self):
        with standalone(self, count=4) as path:
            self.check_python_tools(socket_path=path)
            self.data["turn_id"] = str(uuid4())
            status, _ = self.infer(
                [
                    {"type": "python", "source": "826 * 626 + 199 = 521,675"},
                    {"type": "delivery", "body": "517275"},
                ],
                socket_path=path,
            )
            self.assertEqual(status, 200)
            self.assertIn("517275", self.prompts[1])
            self.assertNotIn("521,675", self.prompts[1])
            self.data["turn_id"] = str(uuid4())
            self.data["history"][-1]["body"] = (
                "Compute the exact value of 764 * 626 + 199 in digits."
            )
            status, reply = self.infer(
                [
                    {"type": "python", "source": "764 * 626 + 199 = 479,494"},
                    {"type": "delivery", "body": "318563"},
                ],
                socket_path=path,
            )
            self.assertEqual(status, 200)
            self.assertEqual(reply["body"], "478463")
        self.assertNotIn(path, str(self.prompts))

    def check_python_tools(self, **executor):
        status, reply = self.infer(
            [
                {"type": "script", "path": SCRIPT, "stdin": ""},
                {
                    "type": "python",
                    "source": "from pathlib import Path\nassert not Path('assets/demo.bin').exists()\nprint(258+7)",
                },
                {"type": "delivery", "body": "The result is 265."},
            ],
            **executor,
        )
        self.assertEqual(status, 200)
        self.assertEqual(reply["body"], "The result is 265.")
        self.assertIn("258", self.prompts[1])
        self.assertIn("265", self.prompts[2])
        self.assertNotIn("print(sum", str(self.prompts))

    def test_generated_equation_discards_only_numeric_predictions(self):
        self.assertEqual(
            generated_source("871 * 626 + 199 = 548,035"), "print(871 * 626 + 199)"
        )
        for source in (
            "a = 2",
            "print(8 == 9)",
            "a = 2\nprint(a)",
            "2 * 3 == 6",
            "1 + 2 = 3\nprint(7)",
            "1 + 2 = f()",
            "a + b = 3",
            "1 + 2 = 4 # note",
            None,
            {},
        ):
            self.assertEqual(generated_source(source), source)

    def test_integer_result_binding_excludes_other_programs_and_inputs(self):
        self.assertEqual(exact_integer("Compute 9 - 13", "print(9-13)", "-4\n"), "-4")
        for task, program, output in (
            ("9-13", "print(9-13)", "4\n5"),
            ("9-13", "print(9-13)", "total -4"),
            ("9-13", "print(9-13)", "-4.0"),
            ("9-13", "print(9-13)\nprint(8)", "-4"),
            ("9-13", "print(9+13)", "22"),
            ("19-13", "print(9-13)", "-4"),
            ("9-13+4", "9-13", "-4"),
        ):
            self.assertIsNone(exact_integer(task, program, output))

    def test_named_single_source_requires_read_before_delivery(self):
        self.data["skill"] = f"Use {REF} to answer the question."
        status, _ = self.infer(
            [{"type": "delivery", "body": "An invented answer."}],
            files={REF: BUNDLE[REF]},
        )
        self.assertEqual(status, 502)
        self.assertNotIn('"enum": ["question", "delivery"]', self.prompts[0])

    def test_model_cannot_inject_operator_trace(self):
        status, _ = self.infer(
            [{"type": "delivery", "body": "42", "_trace": ["python"]}],
            files={REF: BUNDLE[REF]},
        )
        self.assertEqual(status, 502)

    def test_socket_trace_requires_exact_root_owned_target(self):
        from unittest.mock import patch

        from hivelane_worker.hosted_turn import selected_for_trace

        socket_path = str(self.state / "execute.sock")
        self.assertFalse(selected_for_trace(socket_path, SKILL_ID))
        self.assertFalse(selected_for_trace(None, SKILL_ID))
        marker = self.state / "trace-skill"
        marker.write_text(SKILL_ID)
        with patch.object(
            Path, "lstat", return_value=Mock(st_uid=0, st_mode=0o100644, st_size=36)
        ):
            self.assertTrue(selected_for_trace(socket_path, SKILL_ID))
            self.assertFalse(selected_for_trace(socket_path, str(uuid4())))
        with patch.object(
            Path, "lstat", return_value=Mock(st_uid=0, st_mode=0o100666, st_size=36)
        ):
            self.assertFalse(selected_for_trace(socket_path, SKILL_ID))
