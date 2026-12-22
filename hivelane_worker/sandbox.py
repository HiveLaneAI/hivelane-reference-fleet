"""Disposable, offline Linux containers for a single hosted Python invocation."""

import base64
import json
import os
import re
import selectors
import subprocess
import time
import unicodedata
from uuid import uuid4

MAX_OUTPUT = 8192
TIMEOUT = 12


class SandboxError(RuntimeError):
    """A bounded execution failed. Do not expose Docker or script diagnostics."""


# This constant is the only Python sent in argv. Files go over the stdin pipe.
# The second interpreter starts with a clean environment and a new stdin.
_BOOTSTRAP = """
import base64, json, os, sys, tempfile
from pathlib import Path

status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
if (os.getuid() != 65532 or int(status["Seccomp"]) != 2 or int(status["NoNewPrivs"]) != 1
        or int(status["CapEff"], 16) or not os.statvfs("/").f_flag & os.ST_RDONLY):
    sys.exit(1)
os.umask(0o077)
filename, files, stdin = json.load(sys.stdin.buffer)
for name, encoded in files.items():
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(base64.b64decode(encoded, validate=True))
# Display the result of a lone generated expression as in a Python REPL.
# Parse untrusted source only here inside the disposable container.
if filename == "generated.py":
    import ast
    program = Path(filename)
    text = program.read_text(encoding="utf-8")
    try:
        ast.parse(text, mode="eval")
    except SyntaxError:
        pass
    else:
        program.write_text("__import__('sys').displayhook((\\n" + text + "\\n))", encoding="utf-8")
with tempfile.TemporaryFile(dir="/work") as data:
    data.write(stdin.encode())
    data.seek(0)
    os.dup2(data.fileno(), 0)
env = {"LANG": "C.UTF-8", "TMPDIR": "/work", "HOME": "/work", "PATH": "/usr/local/bin:/usr/bin:/bin"}
os.execve(sys.executable, [sys.executable, "-BS", "--", filename], env)
"""


def _payload(source, stdin, files, filename):
    if (
        not isinstance(source, str)
        or not source.strip()
        or "\0" in source
        or len(source.encode()) > 256 * 1024
        or not isinstance(stdin, str)
        or len(stdin.encode()) > 64 * 1024
        or not isinstance(filename, str)
        or not isinstance(files, dict)
        or len(files) > 128
    ):
        raise ValueError
    if filename == "generated.py":
        if files:
            raise ValueError
    elif not filename.startswith("scripts/") or not filename.endswith(".py"):
        raise ValueError

    program = source.encode()
    if files.get(filename, program) != program:
        raise ValueError
    package = {**files, filename: program}
    names = set()
    size = 0
    for name, data in package.items():
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= 256
            or not name.isprintable()
            or "\\" in name
            or ":" in name
            or any(
                not part or part.endswith((".", " ")) or len(part.encode()) > 255
                for part in name.split("/")
            )
            or not isinstance(data, bytes)
        ):
            raise ValueError
        size += len(data)
        if size > 2 * 1024 * 1024:
            raise ValueError
        names.add(unicodedata.normalize("NFC", name).casefold())
    if len(names) != len(package) or any(
        path.startswith(file + "/") for path in names for file in names
    ):
        raise ValueError
    encoded = {k: base64.b64encode(v).decode("ascii") for k, v in package.items()}
    return json.dumps([filename, encoded, stdin], ensure_ascii=False).encode()


def _docker_env():
    env = {
        k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_CONFIG") if k in os.environ
    }
    if "DOCKER_HOST" in os.environ:
        host = os.environ["DOCKER_HOST"]
        if not host.startswith("unix:///") or len(host) <= len("unix:///"):
            raise ValueError
        env["DOCKER_HOST"] = host
    elif "DOCKER_CONTEXT" in os.environ:
        env["DOCKER_CONTEXT"] = os.environ["DOCKER_CONTEXT"]
    return env


def _command(image, name):
    # Override proxies that the Docker client could otherwise add from its config.
    proxies = ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "no_proxy")
    return [
        "docker",
        "run",
        "--rm",
        "--interactive",
        "--pull=never",
        f"--name={name}",
        "--network=none",
        "--ipc=none",
        "--read-only",
        "--log-driver=none",
        "--user=65532:65532",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs=/work:rw,nosuid,nodev,noexec,size=16m,mode=0700,uid=65532,gid=65532",
        "--workdir=/work",
        "--pids-limit=16",
        "--cpus=1",
        "--memory=128m",
        "--memory-swap=128m",
        "--ulimit=cpu=5:5",
        "--ulimit=nofile=64:64",
        "--ulimit=core=0:0",
        "--ulimit=fsize=8388608:8388608",
        *[f"--env={key}=" for k in proxies for key in (k, k.upper())],
        # A second deadline still applies if the Fleet process is terminated.
        "--entrypoint=/usr/bin/timeout",
        image,
        "-s",
        "KILL",
        "8",
        "/usr/local/bin/python",
        "-IBS",
        "-c",
        _BOOTSTRAP,
    ]


def _exchange(proc, payload):
    """Bound both output buffering and time, including input backpressure."""
    deadline = time.monotonic() + TIMEOUT
    output = bytearray()
    data = memoryview(payload)
    with selectors.DefaultSelector() as streams:
        os.set_blocking(proc.stdin.fileno(), False)
        streams.register(proc.stdin, selectors.EVENT_WRITE)
        streams.register(proc.stdout, selectors.EVENT_READ)
        while streams.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            for key, _ in streams.select(remaining):
                if key.fileobj is proc.stdin:
                    try:
                        data = data[os.write(key.fd, data[:65536]) :]
                    except BlockingIOError:
                        continue
                    if not data:
                        streams.unregister(proc.stdin)
                        proc.stdin.close()
                else:
                    chunk = os.read(key.fd, MAX_OUTPUT + 1 - len(output))
                    if not chunk:
                        streams.unregister(proc.stdout)
                    output.extend(chunk)
                    if len(output) > MAX_OUTPUT:
                        raise ValueError
    if proc.wait(timeout=deadline - time.monotonic()):
        raise ValueError
    return output.decode("utf-8")


def execute(
    image: str,
    *,
    source: str,
    stdin: str = "",
    files: dict[str, bytes] | None = None,
    filename: str = "generated.py",
) -> str:
    """Run a generated program or an explicit package script with its own files."""
    try:
        if not isinstance(image, str) or not re.fullmatch(
            r"sha256:[a-f0-9]{64}", image
        ):
            raise ValueError
        payload = _payload(source, stdin, {} if files is None else files, filename)
        name = "hivelane-python-" + uuid4().hex
        env = _docker_env()
        with subprocess.Popen(
            _command(image, name),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        ) as proc:
            try:
                return _exchange(proc, payload)
            except BaseException:
                # The CLI may already have exited while its container is alive.
                proc.kill()
                subprocess.run(
                    ["docker", "rm", "--force", name],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
                raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SandboxError("Python execution failed or exceeded its limits.") from None
