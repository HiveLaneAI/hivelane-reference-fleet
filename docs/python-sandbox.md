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
test -n "$image_id" && HIVELANE_TEST_PYTHON_IMAGE="$image_id" python -m unittest -v test_sandbox
```

The test variable enables real container tests only. The executor accepts a
full `sha256:` image ID, uses `--pull=never` and fails closed if Docker or the
image is unavailable. There is no host Python fallback.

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
