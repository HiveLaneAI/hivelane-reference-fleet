"""One local Unix stream per Python call, with a standalone executor process."""

import os
import socket
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

from hivelane_worker import sandbox
from test_sandbox import FIXTURE, IMAGE


@contextmanager
def listening(handle, count=1):
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as directory,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        path = os.path.join(directory, "execute.sock")
        listener.bind(path)
        os.chmod(path, 0o600)
        listener.listen()
        listener.settimeout(10)

        def accept():
            for _ in range(count):
                with listener.accept()[0] as peer:
                    handle(peer)

        future = pool.submit(accept)
        yield path
        future.result()


def standalone(test, count=1, expected_status=0):
    # Emulate systemd's Accept=yes with the accepted socket on stdin and stdout.
    host = (
        os.getenv("DOCKER_HOST")
        or subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            text=True,
        ).strip()
    )

    def run(peer):
        result = subprocess.run(
            [sys.executable, "-IB", sandbox.__file__, "--serve-once", IMAGE],
            env={"PATH": os.environ["PATH"], "DOCKER_HOST": host},
            stdin=peer,
            stdout=peer,
            stderr=subprocess.PIPE,
            timeout=22,
            check=False,
        )
        test.assertEqual(result.stderr, b"")
        test.assertEqual(result.returncode, expected_status)

    return listening(run, count)


class SocketTests(unittest.TestCase):
    def test_only_one_local_endpoint_and_valid_payload(self):
        with (
            patch.object(socket, "socket") as connect,
            patch.object(sandbox, "_run") as run,
        ):
            for image, path in (
                (FIXTURE, "/run/execute.sock"),
                (None, None),
                (None, ""),
                (None, "tcp://example.invalid:1234"),
                (None, "relative.sock"),
                (None, "\0abstract"),
            ):
                with self.subTest(path=path), self.assertRaises(sandbox.SandboxError):
                    sandbox.execute(image, socket_path=path, source="pass")
            with self.assertRaises(sandbox.SandboxError):
                sandbox.execute(
                    None,
                    socket_path="/run/execute.sock",
                    source="pass",
                    filename="scripts/../outside.py",
                )
            connect.assert_not_called()
            run.assert_not_called()

    def test_client_rejects_malformed_or_incomplete_responses_without_fallback(self):
        for response in (
            b"",
            b"\0\0\0",
            (sandbox.MAX_OUTPUT + 1).to_bytes(4, "big"),
            b"\0\0\0\x02x",
            b"\0\0\0\x01\xff",
            b"\0\0\0\x01xmore",
        ):

            def respond(peer, response=response):
                request = sandbox._receive_frame(peer, sandbox.MAX_PAYLOAD, 2)
                self.assertEqual(
                    request, sandbox._payload("pass", "", {}, "generated.py")
                )
                peer.sendall(response)

            with (
                self.subTest(response=response),
                patch.object(sandbox, "_run") as run,
                listening(respond) as path,
                self.assertRaises(sandbox.SandboxError),
            ):
                sandbox.execute(None, socket_path=path, source="pass")
            run.assert_not_called()

    def test_server_rejects_invalid_frames_before_launch(self):
        with (
            patch.dict(os.environ, DOCKER_HOST="unix:///run/engine.sock"),
            patch.object(os, "geteuid", return_value=1001),
            patch.object(sandbox, "_run") as run,
        ):
            for request in (
                b"",
                b"\0\0\0\0",
                (sandbox.MAX_PAYLOAD + 1).to_bytes(4, "big"),
                b"\0\0\0\x02x",
                b"\0\0\0\x01xmore",
            ):
                client, server = socket.socketpair()
                with self.subTest(request=request), client, server:
                    client.sendall(request)
                    client.shutdown(socket.SHUT_WR)
                    with self.assertRaises(ValueError):
                        sandbox._serve_once(server, FIXTURE)
            client, server = socket.socketpair()
            with client, server, patch.object(sandbox, "SOCKET_TIMEOUT", 0.02):
                client.sendall(b"\0\0\0\x01x")  # No EOF.
                with self.assertRaises(TimeoutError):
                    sandbox._serve_once(server, FIXTURE)
            run.assert_not_called()

    def test_server_requires_nonroot_local_engine_and_pinned_image(self):
        local = {"DOCKER_HOST": "unix:///run/engine.sock"}
        for uid, env, image in (
            (0, local, FIXTURE),
            (1001, {}, FIXTURE),
            (1001, {"DOCKER_HOST": "tcp://example.invalid:2375"}, FIXTURE),
            (1001, local, "python:3.12-slim"),
        ):
            client, server = socket.socketpair()
            with (
                self.subTest(uid=uid, env=env, image=image),
                client,
                server,
                patch.dict(os.environ, env, clear=True),
                patch.object(os, "geteuid", return_value=uid),
                patch.object(subprocess, "Popen") as spawn,
                self.assertRaises(ValueError),
            ):
                sandbox._send_frame(client, b"private")
                sandbox._serve_once(server, image)
            spawn.assert_not_called()

    def test_host_forwards_opaque_stdin_only(self):
        client, server = socket.socketpair()
        request = b'["/private", {"--privileged": "private"}, "private"]'
        with (
            client,
            server,
            patch.dict(os.environ, DOCKER_HOST="unix:///run/engine.sock"),
            patch.object(os, "geteuid", return_value=1001),
            patch.object(subprocess, "Popen") as spawn,
            patch.object(sandbox, "_exchange", return_value="42\n") as exchange,
        ):
            sandbox._send_frame(client, request)
            sandbox._serve_once(server, FIXTURE)
            self.assertEqual(client.recv(20), b"\0\0\0\x0342\n")
            self.assertEqual(client.recv(1), b"")
            self.assertNotIn("private", str(spawn.call_args))
            self.assertNotIn("--privileged", str(spawn.call_args))
            self.assertIn(FIXTURE, spawn.call_args.args[0])
            self.assertEqual(exchange.call_args.args[1], request)


@unittest.skipUnless(IMAGE, "Set HIVELANE_TEST_PYTHON_IMAGE to run real Docker tests")
class StandaloneTests(unittest.TestCase):
    def test_real_socket_script_and_fresh_generated_call(self):
        with standalone(self, count=2) as path:
            script = sandbox.execute(
                None,
                socket_path=path,
                filename="scripts/main.py",
                source="from pathlib import Path\nprint(input(), len(Path('asset').read_bytes()))",
                files={"asset": bytes(1024 * 1024)},
                stdin="π",
            )
            self.assertEqual(script, "π 1048576\n")
            generated = sandbox.execute(
                None,
                socket_path=path,
                source="import os\nassert os.listdir('.') == ['generated.py']\nprint(6*7)",
            )
            self.assertEqual(generated, "42\n")

    def test_real_failure_returns_no_frame_or_diagnostics(self):
        with (
            standalone(self, expected_status=1) as path,
            self.assertRaises(sandbox.SandboxError) as failure,
        ):
            sandbox.execute(
                None,
                socket_path=path,
                source="print('private')\nraise ValueError('private')",
            )
        self.assertNotIn("private", str(failure.exception))
