"""Local Hosted Skill contract. The Kiro Crew integration replaces only HTTP inference."""

import io
import json
import os
import socket
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from hivelane_worker import hosted, sandbox
from hivelane_worker.hosted import Fleet, make_server, read_key, run_kiro
from test_sandbox_socket import listening

KEY = "k" * 44
SKILL = "Make a staffing estimate from the queue size and capacity per shift."
SKILL_ID = str(uuid4())


@contextmanager
def running(server):
    with server:
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def post(port, action, payload, key=KEY, *, headers=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        conn.request(
            "POST",
            "/v1/hosted/" + action,
            json.dumps(payload).encode(),
            {
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
                **(headers or {}),
            },
        )
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def payload(worker):
    return {
        "skill_id": SKILL_ID,
        "worker_id": worker,
        "turn_id": str(uuid4()),
        "skill": SKILL,
        "history": [{"role": "buyer", "kind": None, "body": "I have 17 tickets."}],
    }


class HostedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.execute = Mock(
            return_value={"type": "question", "body": "How many fit in each shift?"}
        )
        self.fleet = Fleet(self.state, self.execute)
        self.port = self.enterContext(running(make_server(0, KEY, self.fleet)))

    def assign(self, skill=SKILL_ID):
        status, data = post(self.port, "assign", {"skill_id": skill})
        self.assertEqual(status, 200)
        self.assertEqual(data["runtime"], "kiro")
        self.assertRegex(data["worker_id"], r"^kiro-[0-9a-f-]{36}$")
        return data["worker_id"]

    def test_private_transport(self):
        path = self.state / "bearer"
        path.write_text(KEY)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            read_key(path)
        path.chmod(0o600)
        self.assertEqual(read_key(path), KEY)
        for route in ("turn", "assign", "readiness"):
            self.assertEqual(
                post(self.port, route, {"skill": SKILL}, "invalid")[0], 401
            )
        for data in ({"skill_id": SKILL_ID, "skill": SKILL}, {"skill_id": "../danger"}):
            self.assertEqual(post(self.port, "assign", data)[0], 400)
        self.execute.assert_not_called()

    def test_readiness_checks_exact_persisted_assignments_without_turns(self):
        worker = self.assign()
        other = str(uuid4())
        other_worker = self.assign(other)
        unknown = str(uuid4())
        requests = {
            "assignments": [
                {"skill_id": SKILL_ID, "worker_id": worker},
                {"skill_id": other, "worker_id": worker},
                {"skill_id": unknown, "worker_id": other_worker},
            ]
        }
        restarted = Fleet(self.state, self.execute, ready=lambda: True)
        before = restarted.db.read_bytes()
        with running(make_server(0, KEY, restarted)) as port, restarted.lock:
            for _ in range(2):
                self.assertEqual(
                    post(port, "readiness", requests), (200, {"ready": [SKILL_ID]})
                )
            restarted.ready = lambda: False
            self.assertEqual(post(port, "readiness", requests), (200, {"ready": []}))
        self.assertEqual(restarted.db.read_bytes(), before)
        self.assertEqual(restarted.recent, {})
        self.execute.assert_not_called()

    def test_readiness_limits_and_validation(self):
        assignment = {"skill_id": SKILL_ID, "worker_id": self.assign()}
        check = Mock(return_value=True)
        self.fleet.ready = check
        batch = [assignment | {"skill_id": str(uuid4())} for _ in range(127)]
        for request in (
            {
                "assignments": [
                    assignment,
                    *batch,
                    assignment | {"skill_id": str(uuid4())},
                ]
            },
            {"assignments": [assignment, assignment]},
            {"assignments": "not a list"},
            {"assignments": [None]},
            {"assignments": [assignment | {"skill_id": "invalid"}]},
            {"assignments": [assignment | {"worker_id": None}]},
            {"assignments": [assignment | {"skill": SKILL}]},
            {"assignments": [assignment], "model_port": 1},
        ):
            self.assertEqual(post(self.port, "readiness", request), (400, {}))
        check.assert_not_called()
        self.assertEqual(
            post(self.port, "readiness", {"assignments": [assignment, *batch]}),
            (200, {"ready": [SKILL_ID]}),
        )
        check.assert_called_once_with()
        self.execute.assert_not_called()

    def test_readiness_checks_configured_loopback_model_without_sending_bytes(self):
        assignment = {"skill_id": SKILL_ID, "worker_id": self.assign()}
        request = {"assignments": [assignment]}
        model = self.enterContext(socket.socket())
        model.bind(("127.0.0.1", 0))
        model.settimeout(1)
        port = model.getsockname()[1]
        with (
            patch(
                "sys.argv",
                [
                    "hosted",
                    "--state",
                    str(self.state),
                    "--bearer-file",
                    "key",
                    "--model-port",
                    str(port),
                    "--port",
                    "18864" if port != 18864 else "18865",
                ],
            ),
            patch.object(hosted, "read_key", return_value=KEY),
            patch.object(hosted, "make_server") as server,
            patch.object(hosted.subprocess, "run") as process,
        ):
            hosted.main()
            fleet = server.call_args.args[2]
            self.assertEqual(fleet.dispatch("readiness", request), (200, {"ready": []}))
            model.listen()
            self.assertEqual(
                fleet.dispatch("readiness", request), (200, {"ready": [SKILL_ID]})
            )
            with model.accept()[0] as peer:
                peer.settimeout(1)
                self.assertEqual(peer.recv(1), b"")
            self.assertFalse(
                hosted.kiro_ready(self.state, port, socket_path="/missing/socket")
            )
            process.assert_not_called()

    def test_socket_startup_probes_the_configured_path_and_never_uses_docker(self):
        def probe(peer):
            request = sandbox._receive_frame(peer, sandbox.MAX_PAYLOAD, 2)
            self.assertEqual(
                request, sandbox._payload("print(17)", "", {}, "generated.py")
            )
            sandbox._send_frame(peer, b"17\n")

        with (
            listening(probe) as path,
            patch(
                "sys.argv",
                [
                    "hosted",
                    "--state",
                    str(self.state),
                    "--bearer-file",
                    "key",
                    "--sandbox-socket",
                    path,
                ],
            ),
            patch.object(hosted, "read_key", return_value=KEY),
            patch.object(hosted, "docker_environment") as docker,
            patch.object(hosted, "make_server") as server,
            patch.object(hosted.subprocess, "run") as turn,
            patch("sys.stderr", new_callable=io.StringIO) as log,
        ):
            hosted.main()
            fleet = server.call_args.args[2]
            self.assertTrue(fleet.python_enabled)
            turn.return_value.stdout = json.dumps(self.execute.return_value)
            self.assertEqual(fleet.execute({}), self.execute.return_value)
            self.assertEqual(turn.call_args.args[0][-2:], ["", path])
            self.assertNotIn("DOCKER_HOST", turn.call_args.kwargs["env"])
            self.assertNotIn(path, str(turn.call_args.kwargs))
            self.assertEqual(log.getvalue(), "")
            docker.assert_not_called()

    def test_invalid_executor_or_probe_stops_startup(self):
        args = [
            "hosted",
            "--state",
            str(self.state),
            "--bearer-file",
            "key",
            "--sandbox-socket",
            "/run/execute.sock",
        ]
        for extra in ([], ["--sandbox-image", "sha256:" + "f" * 64]):
            with (
                self.subTest(extra=extra),
                patch("sys.argv", args + extra),
                patch("sys.stderr", new_callable=io.StringIO),
                patch.object(hosted, "read_key", return_value=KEY),
                patch.object(hosted, "execute", return_value="unexpected") as execute,
                patch.object(hosted, "make_server") as server,
                self.assertRaises(SystemExit),
            ):
                hosted.main()
            server.assert_not_called()
            self.assertEqual(execute.call_count, 0 if extra else 1)

    def test_trace_is_stripped_and_limited_to_uuids_and_known_actions(self):
        data = payload("worker-id")
        steps = ["read", "script", "python"]
        with (
            patch.object(hosted.subprocess, "run") as turn,
            patch("sys.stderr", new_callable=io.StringIO) as log,
        ):

            def traced(request, actions):
                turn.return_value.stdout = json.dumps(
                    self.execute.return_value | {"_trace": actions}
                )
                return run_kiro(
                    request, self.state, 18865, socket_path="/run/execute.sock"
                )

            for request, actions in (
                (data, "python"),
                (data, ["private"]),
                (data, steps * 2),
                (data | {"turn_id": "private"}, steps),
                (data | {"skill_id": "private"}, steps),
            ):
                with self.assertRaises(ValueError):
                    traced(request, actions)
            self.assertEqual(log.getvalue(), "")
            self.assertEqual(traced(data, steps), self.execute.return_value)
            self.assertEqual(
                json.loads(log.getvalue()),
                {"turn_id": data["turn_id"], "skill_id": SKILL_ID, "steps": steps},
            )

    def test_assignment_is_durable_and_replies_are_bound(self):
        worker = self.assign()
        self.assertEqual(worker, self.assign())
        other = self.assign(str(uuid4()))
        self.assertNotEqual(worker, other)
        self.execute.assert_not_called()
        data = payload(worker)
        self.assertEqual(post(self.port, "turn", data | {"worker_id": other})[0], 409)
        result = post(self.port, "turn", data)
        self.assertEqual(
            result, (200, {"worker_id": worker, **self.execute.return_value})
        )
        self.assertEqual(post(self.port, "turn", data), result)
        self.assertEqual(post(self.port, "turn", data | {"skill": "other"})[0], 409)
        self.execute.assert_called_once()
        restarted = Fleet(self.state, self.execute)
        with running(make_server(0, KEY, restarted)) as port:
            self.assertEqual(
                post(port, "assign", {"skill_id": SKILL_ID})[1]["worker_id"], worker
            )
            self.assertEqual(post(port, "turn", data)[0], 409)
        for path in self.state.iterdir():
            self.assertNotIn(SKILL.encode(), path.read_bytes())
            self.assertNotIn(b"17 tickets", path.read_bytes())
            self.assertNotIn(b"How many fit", path.read_bytes())

    def test_turn_limits_and_fail_closed(self):
        worker = self.assign()
        data = payload(worker)
        for invalid in (
            {"skill": "a" * 262145},
            {"turn_id": "not-a-uuid"},
            {"turn_id": "A" * 8 + data["turn_id"][8:]},
            {"turn_id": data["turn_id"] + "\r\nX-Other: value"},
            {"turn_id": "a" * 36},
            {"turn_id": None},
            {"history": []},
            {"history": [{"role": "worker", "body": "x", "kind": "delivery"}]},
            {"history": [{"role": "buyer", "body": "x", "kind": "delivery"}]},
            {"other": "x"},
        ):
            self.assertEqual(post(self.port, "turn", data | invalid)[0], 400)
        self.execute.assert_not_called()
        self.execute.side_effect = RuntimeError(SKILL)
        failure = post(self.port, "turn", data)
        self.assertEqual(failure[0], 502)
        self.assertNotIn(SKILL, str(failure))
        self.assertEqual(post(self.port, "turn", data)[0], 409)
        self.execute.assert_called_once()
        self.execute.side_effect = None
        for output in (
            {"type": "invalid", "body": "no"},
            {"type": "delivery", "body": SKILL},
            {"type": "question", "body": " "},
            {"type": "delivery", "body": "x", "extra": 1},
        ):
            self.execute.return_value = output
            self.assertEqual(post(self.port, "turn", payload(worker))[0], 502)

    def test_busy_requests_do_not_reserve_a_turn_and_expired_replies_do_not_rerun(self):
        worker = self.assign()
        data = payload(worker)
        with self.fleet.lock:
            self.assertEqual(
                post(self.port, "turn", data),
                (503, {"error": "busy", "started": False}),
            )
            self.assertEqual(self.assign(), worker)
            self.execute.assert_not_called()
        self.assertEqual(post(self.port, "turn", data)[0], 200)
        with patch("hivelane_worker.hosted.time.monotonic", return_value=float("inf")):
            self.fleet.expire()
        self.assertEqual(self.fleet.recent, {})
        self.assertEqual(post(self.port, "turn", data)[0], 409)
        self.execute.assert_called_once()

    def test_full_pool_distinguishes_busy_from_reserved_or_completed_turns(self):
        worker = self.assign()
        fleet = Fleet(self.state, self.execute, max_concurrent_turns=2)
        first, second, pending = (payload(worker) for _ in range(3))
        previous = payload(worker)
        cached = fleet.dispatch("turn", previous)
        ready = threading.Barrier(3, timeout=3)
        finish = threading.Event()

        def pause(_data):
            ready.wait()
            self.assertTrue(finish.wait(5))
            return self.execute.return_value

        self.execute.side_effect = pause
        with ThreadPoolExecutor(max_workers=2) as pool:
            turns = [
                pool.submit(fleet.dispatch, "turn", job) for job in (first, second)
            ]
            try:
                ready.wait()
                self.assertEqual(
                    fleet.dispatch("turn", pending),
                    (503, {"error": "busy", "started": False}),
                )
                self.assertEqual(fleet.dispatch("turn", previous), cached)
                self.assertEqual(fleet.dispatch("turn", first), (409, {}))
                self.assertEqual(
                    fleet.dispatch("turn", pending | {"skill_id": str(uuid4())}),
                    (409, {}),
                )
                restarted = Fleet(self.state, self.execute)
                with restarted.lock:
                    self.assertEqual(restarted.dispatch("turn", previous), (409, {}))
                    self.assertEqual(restarted.dispatch("turn", second), (409, {}))
            finally:
                finish.set()
            for turn in turns:
                self.assertEqual(turn.result()[0], 200)
        self.execute.side_effect = None
        self.assertEqual(fleet.dispatch("turn", pending)[0], 200)
        self.assertEqual(self.execute.call_count, 4)

    def test_capacity_is_bounded_and_socket_executor_stays_serial(self):
        for count in (0, 9, True, 1.5):
            with self.subTest(count=count), self.assertRaises(ValueError):
                Fleet(self.state, self.execute, max_concurrent_turns=count)
        with (
            patch(
                "sys.argv",
                [
                    "hosted",
                    "--state",
                    str(self.state),
                    "--bearer-file",
                    "key",
                    "--max-concurrent-turns",
                    "2",
                    "--sandbox-socket",
                    "/run/example.sock",
                ],
            ),
            patch("sys.stderr", new_callable=io.StringIO),
            patch.object(hosted, "read_key") as key,
            self.assertRaises(SystemExit),
        ):
            hosted.main()
        key.assert_not_called()

    def test_kiro_crew_subprocess_and_follow_up_over_local_model_transport(self):
        requests = []
        turns = []
        answers = [
            {"type": "question", "body": "What is the per-shift capacity?"},
            {"type": "delivery", "body": "4 shifts and 3 unused slots."},
        ]

        class Model(BaseHTTPRequestHandler):
            def do_POST(handler):
                body = json.loads(
                    handler.rfile.read(int(handler.headers["Content-Length"]))
                )
                requests.append(
                    (handler.path, handler.headers.get("Authorization"), body)
                )
                turns.append(handler.headers.get_all("X-Hivelane-Turn-Id"))
                turn = len(requests)
                response = {
                    "choices": [
                        {
                            "finish_reason": "length" if turn == 3 else "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(answers[min(1, turn - 1)]),
                            },
                        }
                    ]
                }
                if turn == 4:
                    response["choices"][0]["message"]["tool_calls"] = [
                        {"name": "forbidden"}
                    ]
                content = json.dumps(response).encode()
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(content)))
                handler.end_headers()
                handler.wfile.write(content)

            def log_message(self, *_):
                pass

        with running(ThreadingHTTPServer(("127.0.0.1", 0), Model)) as port:
            self.execute.side_effect = lambda data: run_kiro(data, self.state, port)
            worker = self.assign()
            data = payload(worker)
            expected = [data["turn_id"]]
            first = post(
                self.port, "turn", data, headers={"X-Hivelane-Turn-Id": str(uuid4())}
            )
            self.assertEqual(first, (200, {"worker_id": worker, **answers[0]}))
            self.assertEqual(post(self.port, "turn", data), first)
            data["turn_id"] = str(uuid4())
            expected.append(data["turn_id"])
            data["history"].extend(
                [
                    {"role": "worker", "body": first[1]["body"], "kind": "question"},
                    {"role": "buyer", "body": "5 per shift.", "kind": None},
                ]
            )
            self.assertEqual(
                post(self.port, "turn", data),
                (200, {"worker_id": worker, **answers[1]}),
            )
            for _ in range(2):
                invalid_reply = payload(worker)
                expected.append(invalid_reply["turn_id"])
                self.assertEqual(post(self.port, "turn", invalid_reply), (502, {}))
        self.assertEqual(len(requests), 4)
        self.assertEqual(turns, [[turn_id] for turn_id in expected])
        for turn_id in expected:
            self.assertNotIn(turn_id, str(requests))
        endpoint, auth, request = requests[1]
        self.assertEqual(endpoint, "/v1/chat/completions")
        self.assertIsNone(auth)
        self.assertNotIn("tools", request)
        self.assertNotIn(KEY, str(request))
        self.assertNotIn(SKILL_ID, str(request))
        self.assertEqual(
            [m["role"] for m in request["messages"]],
            ["system", "user", "assistant", "user"],
        )
        self.assertEqual(json.loads(request["messages"][2]["content"]), answers[0])
        self.assertFalse(
            any(name.startswith("worker-") for name in os.listdir(self.state))
        )
