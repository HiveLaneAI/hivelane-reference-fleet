"""Python executor contract. Opt in to the real container suite with a local image ID."""

import json
import os
import subprocess
import time
import unittest
from unittest.mock import patch

from hivelane_worker import sandbox

IMAGE = os.environ.get("HIVELANE_TEST_PYTHON_IMAGE")
FIXTURE = "sha256:" + "a" * 64


class SandboxTests(unittest.TestCase):
    def test_reject_invalid_input_before_docker(self):
        invalid = [
            {"image": "python:3.12-slim"},
            {"image": "--privileged"},
            {"image": FIXTURE + "\n"},
            {"source": "\0"},
            {"source": "€" * (100 * 1024)},
            {"stdin": "x" * 65537},
            {"filename": "assets/main.py"},
            {"filename": "scripts/../main.py"},
            {"filename": "/scripts/main.py"},
            {"filename": "scripts/main.sh"},
            {"files": {"assets/private.txt": b"generated code cannot see this"}},
        ]
        for path in (
            "/absolute",
            "./file",
            "assets/",
            "assets//file",
            "assets/../file",
            "assets/./file",
            "assets/x\\y",
            "assets/C:/file",
            "scripts/m.py\0",
            "references/\n",
        ):
            invalid.append({"filename": "scripts/m.py", "files": {path: b"data"}})
        for files in (
            {"assets/B": b"x", "assets/b": b"y"},
            {"assets/a": b"x", "assets/a/b": b"y"},
            {"scripts/m.py": b"print('changed')"},
            {"assets/p.png": "text"},
            {"assets/large": bytes(2 * 1024 * 1024 + 1)},
        ):
            invalid.append({"filename": "scripts/m.py", "files": files})
        with patch.object(subprocess, "Popen") as popen:
            for i, changes in enumerate(invalid):
                with self.subTest(i=i), self.assertRaises(sandbox.SandboxError):
                    sandbox.execute(**({"image": FIXTURE, "source": "pass"} | changes))
            popen.assert_not_called()

    def test_failure_to_launch_never_runs_on_host_or_exposes_errors(self):
        with (
            patch.object(
                subprocess, "Popen", side_effect=FileNotFoundError("private")
            ) as spawn,
            self.assertRaises(sandbox.SandboxError) as failure,
        ):
            sandbox.execute(
                FIXTURE, source="print('private source')", stdin="private input"
            )
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(spawn.call_args.args[0][:2], ["docker", "run"])

    def test_docker_host_must_be_a_unix_socket(self):
        with (
            patch.dict(os.environ, DOCKER_HOST="tcp://example.invalid:2375"),
            patch.object(subprocess, "Popen") as spawn,
            self.assertRaises(sandbox.SandboxError),
        ):
            sandbox.execute(FIXTURE, source="pass")
        spawn.assert_not_called()

    def test_timeout_forces_removal_on_the_same_daemon(self):
        host = "unix:///operator/isolated.sock"
        with (
            patch.dict(os.environ, DOCKER_HOST=host),
            patch.object(subprocess, "Popen") as spawn,
            patch.object(sandbox, "_exchange", side_effect=TimeoutError),
            patch.object(subprocess, "run") as cleanup,
            self.assertRaises(sandbox.SandboxError),
        ):
            sandbox.execute(FIXTURE, source="pass")
        proc = spawn.return_value.__enter__.return_value
        proc.kill.assert_called_once_with()
        name = next(
            arg[7:] for arg in spawn.call_args.args[0] if arg.startswith("--name=")
        )
        self.assertRegex(name, r"^hivelane-python-[0-9a-f]{32}$")
        self.assertEqual(cleanup.call_args.args[0], ["docker", "rm", "--force", name])
        self.assertEqual(cleanup.call_args.kwargs["env"]["DOCKER_HOST"], host)
        self.assertEqual(cleanup.call_args.kwargs["env"], spawn.call_args.kwargs["env"])

    def test_container_flags_and_payload_separation(self):
        context = {
            "HOME": "/operator",
            "PATH": "/usr/bin",
            "DOCKER_CONTEXT": "isolated",
            "DOCKER_CONFIG": "/operator/docker",
        }
        with (
            patch.dict(
                os.environ, context | {"PRIVATE_FIXTURE": "private"}, clear=True
            ),
            patch.object(subprocess, "Popen", side_effect=OSError) as spawn,
            self.assertRaises(sandbox.SandboxError),
        ):
            sandbox.execute(
                FIXTURE,
                source="print('private source')",
                filename="scripts/private.py",
                stdin="private input",
                files={"assets/private.png": b"private bytes"},
            )
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env, context)
        self.assertNotIn("private", str(spawn.call_args))
        args = spawn.call_args.args[0]
        for option in (
            "--pull=never",
            "--rm",
            "--network=none",
            "--read-only",
            "--ipc=none",
            "--user=65532:65532",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--log-driver=none",
            "--memory=128m",
            "--memory-swap=128m",
            "--pids-limit=16",
            "--cpus=1",
            FIXTURE,
        ):
            self.assertIn(option, args)
        self.assertFalse(
            any(
                arg.startswith(("--mount", "--volume", "-v", "--privileged"))
                for arg in args
            )
        )


@unittest.skipUnless(IMAGE, "Set HIVELANE_TEST_PYTHON_IMAGE to run real Docker tests")
class DockerTests(unittest.TestCase):
    def test_generated_expression_and_print_execute_once(self):
        self.assertEqual(sandbox.execute(IMAGE, source="864 * 626 + 199"), "541063\n")
        self.assertEqual(sandbox.execute(IMAGE, source="print(7)"), "7\n")

    def test_script_with_files_and_fresh_generated_call(self):
        source = """
import json
from pathlib import Path
from helper import amount

Path("private-task-marker").write_text("one")
rate = int(Path("references/cost.txt").read_text())
binary = Path("assets/example.bin").read_bytes()
print(json.dumps([amount(int(input())) * rate, binary.hex()]))
"""
        result = sandbox.execute(
            IMAGE,
            filename="scripts/order.py",
            source=source,
            stdin="7\n",
            files={
                "scripts/order.py": source.encode(),
                "scripts/helper.py": b"def amount(x): return x + 3",
                "references/cost.txt": b"11",
                "assets/example.bin": b"\x00\xff",
            },
        )
        self.assertEqual(json.loads(result), [110, "00ff"])
        generated = """
import os
from pathlib import Path
assert os.getuid() == 65532
assert "HIVELANE_SANDBOX_FIXTURE" not in os.environ
assert os.statvfs("/").f_flag & os.ST_RDONLY
assert Path.cwd() == Path("/work")
assert os.listdir(".") == ["generated.py"]
print(input()[::-1])
"""
        with patch.dict(os.environ, HIVELANE_SANDBOX_FIXTURE="local fixture"):
            result = sandbox.execute(IMAGE, source=generated, stdin="αβγ")
        self.assertEqual(result, "γβα\n")

    def test_script_edits_are_discarded_with_the_workspace(self):
        source = """
from pathlib import Path
path = Path("assets/price.txt")
print(path.read_text())
path.write_text("mutated")
Path("SKILL.md").unlink()
"""
        package = {"SKILL.md": b"fixture", "assets/price.txt": b"original"}
        for _ in range(2):
            result = sandbox.execute(
                IMAGE,
                source=source,
                filename="scripts/price.py",
                files=package,
            )
            self.assertEqual(result, "original\n")
            self.assertEqual(
                package, {"SKILL.md": b"fixture", "assets/price.txt": b"original"}
            )

    def test_same_script_path_with_independent_data_and_large_payload(self):
        source = """
import sys
from pathlib import Path
with open("scratch", "x") as scratch:
    scratch.write("scratch for this call")
data = Path("assets/table.bin").read_bytes()
print(data[-1], len(data), len(sys.stdin.read()))
"""
        for value in (7, 11):
            with self.subTest(value=value):
                result = sandbox.execute(
                    IMAGE,
                    source=source,
                    filename="scripts/report.py",
                    files={"assets/table.bin": bytes([value]) * 131072},
                    stdin="i" * 65536,
                )
                self.assertEqual(result, f"{value} 131072 65536\n")

    def test_failure_discards_partial_stdout_and_private_stderr(self):
        with self.assertRaises(sandbox.SandboxError) as failure:
            sandbox.execute(
                IMAGE,
                source="print('private result')\nraise ValueError('private error')",
            )
        self.assertNotIn("private", str(failure.exception))

    def test_excessive_output_is_rejected(self):
        with self.assertRaises(sandbox.SandboxError):
            sandbox.execute(IMAGE, source="print('x' * 100000)")

    def test_wall_deadline_terminates_job_then_next_job_succeeds(self):
        started = time.monotonic()
        with self.assertRaises(sandbox.SandboxError):
            sandbox.execute(IMAGE, source="import time\ntime.sleep(60)")
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(sandbox.execute(IMAGE, source="print(5 + 9)"), "14\n")
