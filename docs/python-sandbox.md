# Hosted Python sandbox

Each Python tool invocation gets a fresh Linux container. Kiro can request a
packaged script by its relative path or write a Python program for a calculation.
The operator selects the Docker endpoint and image. Customers, skills and model
outputs cannot select Docker flags or host paths.

## Local check

Use a dedicated Linux Docker engine or a disposable Linux VM. The operator
needs the Docker CLI and a trusted, preloaded Python 3.12 slim Debian image.
Use an isolated Docker configuration without credentials and select the intended
local engine using `DOCKER_CONTEXT` or a `unix:///` socket in `DOCKER_HOST`.
An explicit socket takes precedence in these standalone tests. The hosted service requires a local Unix socket. Verify the image's origin and version
before use. Resolve its immutable local ID for the check.

```sh
image_id=$(docker image inspect --format '{{.Id}}' python:3.12-slim)
test -n "$image_id" && HIVELANE_TEST_PYTHON_IMAGE="$image_id" python -m unittest -v test_sandbox test_sandbox_socket
```

The test variable enables real container tests only. The executor accepts a
full `sha256:` image ID, uses `--pull=never` and fails closed if Docker or the
image is unavailable. There is no host Python fallback. Run the socket suite as
a non-root user. It starts a process for each accepted connection and tests
real Docker jobs without installing a system service.

## Standalone Unix socket

Use `--sandbox-socket /run/hivelane-python/execute.sock` on the
[Fleet command](hosted-skills.md#start-the-local-services) when Kiro runs
without Docker access. Fleet probes the same socket at startup. The host runs
the standalone standard-library file `hivelane_worker/sandbox.py` from the same
revision as Fleet. Give a dedicated non-root executor account access to the
isolated engine and a clean Docker configuration. Only this account needs
the Docker CLI.

Configure a host listener for an `AF_UNIX` stream, with one process per
connection. For example, use a systemd socket with
`ListenStream=/run/hivelane-python/execute.sock`, `Accept=yes`,
`SocketMode=0600` and `SocketUser=10001` if Fleet's host UID is 10001.
Use the actual mapped UID. Keep the directory root-controlled and mount it
read-only into Fleet. Anyone who can connect can request a job. Limit
concurrent connections and restrict access to that Fleet instance.

The matching service template uses `StandardInput=socket` and
`StandardOutput=socket`. Supply a fixed `DOCKER_HOST=unix:///path/to/engine.sock`
and a verified full image ID in the service configuration. The following shows
the process invocation with placeholders for operator-controlled values.

```sh
/usr/bin/python3 -IB /opt/hivelane/hivelane_worker/sandbox.py --serve-once "$image_id"
```

### Wire format

Each side sends one frame and shuts down its write half. A frame starts with
an unsigned four-byte big-endian byte count followed by exactly that many
bytes. The reader requires EOF. There is one request per connection and no
HTTP, retry or second endpoint.

1. Fleet validates the program and files, then sends a nonempty UTF-8 JSON
   array `[filename, files, stdin]` of at most 4 MiB. The files object maps
   relative paths to standard Base64 text and includes the program.
2. The host checks framing and sends the opaque bytes to the fixed container
   on stdin. The container unpacks the package. Request contents never become
   host paths, engine options, environment variables or host command arguments.
3. Success returns up to 8 KiB of UTF-8 stdout in one frame. The executor closes
   without a success frame on failure. Missing, truncated, oversized and extra
   data fail the call. The request read and frame writes each have a three-second
   deadline. The client allows eighteen seconds for a response, including
   container execution and cleanup.

### Optional tool trace

Tracing is off by default. For a single test skill, an operator can place
its canonical UUID in a regular file named `trace-skill` beside the socket.
The file must be owned by root, readable by Fleet, at most 37 bytes, and
writable only by root. Fleet emits one JSON record to stderr for a matching
completed turn, containing only `turn_id`, `skill_id` and the ordered `steps`
(`read`, `script`, `python`). Protect these identifiers and remove the file
after verification. Model-supplied trace fields fail the turn.

## Invocation contract

* The working directory is `/work`. A packaged script receives a private
  disposable copy of the skill files supplied to this invocation. It can read
  a reference by relative path, import a sibling module and modify its own copy.
  Changes disappear when the invocation exits. The original package stays
  unchanged. Generated Python starts with just `generated.py` in its workspace.
  Both receive the supplied UTF-8 standard input. A lone generated expression displays its value as in a Python console. Bundled scripts must print their results.
* The executor accepts up to 256 KiB of Python source, 64 KiB of standard input,
  128 additional files and 2 MiB of files including the program. Upload and
  model limits may be smaller. There are no host bind mounts. A fixed bootstrap
  creates regular files from a bounded stdin payload, then replaces itself with
  Python using a clean environment.
* A successful call returns at most 8 KiB of UTF-8 standard output. Treat it as
  untrusted data. Excess output, invalid UTF-8, timeouts and nonzero exits
  discard the result. Standard error and Docker logs are suppressed. A script
  can deliberately print anything it receives, so keep secrets out of packages
  and inputs.
* Code runs as UID 65532 with no additional capabilities, no privilege gain,
  Docker seccomp filtering, isolated networking and a read-only root. The work
  area is a 16 MiB tmpfs. Limits include one CPU, 128 MiB RAM, 16 processes,
  64 open files, 8 MiB per file and five CPU seconds per process. The inner
  wall deadline is eight seconds. The CLI deadline is twelve seconds with up
  to three more seconds for forced cleanup on errors.

The Docker daemon is a high-trust dependency. Keep it separate from production
data and unrelated workloads. Linux containers share their engine's kernel.
Use a dedicated, patched isolation boundary and verify resource enforcement
before accepting untrusted public workloads. Review the [Docker run
options](https://docs.docker.com/reference/cli/docker/container/run/),
[seccomp defaults](https://docs.docker.com/engine/security/seccomp/) and
[client proxy settings](https://docs.docker.com/engine/cli/proxy/).
