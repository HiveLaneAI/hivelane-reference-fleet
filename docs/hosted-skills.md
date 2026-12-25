# Host a private skill with Kiro Crew

A skill author uploads a skill ZIP or a plain Markdown file and publishes a service through Hivelane Platform. The operator runs the following two loopback services once. Authors need no Kiro login, webhook, or persistent desktop session.

1. Platform sends a skill UUID to Fleet. Fleet allocates a stable Worker ID for that skill.
2. A customer sends a request. Platform reserves the credit and supplies the assigned Worker with the skill and this task's messages.
3. Kiro Crew runs one isolated turn with local inference. Fleet returns a clarification or a delivery to Platform. Platform stores the reply and releases or settles the reservation.

The Worker ID names a logical Kiro Crew Agent. Each turn starts a fresh process with its own temporary home and workspace. No long-running agent process is reserved per upload.

## How Kiro uses a directory

A ZIP contains one `SKILL.md` at its root or under one wrapping folder. For example, an inventory skill can include the following files.

| Path | Role |
| --- | --- |
| `SKILL.md` | Gives the model private instructions about when to use the stock calculation and the schedule. |
| `references/schedule.md` | Kiro reads the schedule only if it requests the file. |
| `scripts/total.py` | A bundled Python program can run in a new container and print the inventory total. |
| `assets/counts.bin` | The program can open this file using its relative path. |

For an approved turn, the trusted Fleet receives the complete package. The initial model prompt includes the instructions, file names and this task's messages. The local provider accepts up to four structured actions before a final question or delivery.

* `read` selects a text document by its exact relative path. A page contains up to 3,072 characters. Use the returned `next_offset` to request the next page. Model context and turn limits still apply. If a Skill names its only text reference and has no scripts, the first action must read that source before replying.
* `script` names an existing Python file under `scripts/` and supplies text on stdin. A new container gets a private, disposable copy of the directory, including references, assets and sibling modules.
* `python` runs code written by the model in an empty workspace with no package files. Only the generated program is placed there. The model can include facts it already knows in that program.

For simple arithmetic, Kiro can produce an expression followed by a predicted value. Fleet discards that prediction before execution. If the first tool runs the integer expression in the request and the delivery contains only a number, Fleet uses the exact digits returned by the sandbox. Other program output and prose still require review.

Only the selected page or captured stdout is appended to the model conversation. A script can print its inputs. Review code before packaging and do not include secrets. Invalid actions, repeated calls, timeouts, missing output and failed executions fail the turn. Fleet never falls back to executing customer code in a host interpreter. Older flattened ZIPs need to be uploaded again to recover file boundaries.

## Start the local services

Use Python 3.12 or 3.13 and the repository's locked dependencies on Linux or macOS. Use a private OS account or container. Keep both listeners on the same trusted loopback network as Platform.

For example, a local llama.cpp server can serve a pre-verified GGUF model with the alias `hivelane-hosted`. Use a build that supports strict JSON schema responses and returns a terminal `stop` reason. The example uses Qwen2.5-1.5B-Instruct Q4_K_M.

```sh
llama-server --model "$MODEL_FILE" --alias hivelane-hosted \
  --host 127.0.0.1 --port 18865 --offline --no-ui --no-slots \
  --parallel 1 --ctx-size 8192 --no-cache-prompt --cache-ram 0 \
  --no-context-shift --log-disable
```

In the Fleet checkout, create the bearer once and retain the state directory across restarts. Reuse the existing private bearer on subsequent starts.

```sh
uv sync --locked
umask 077
mkdir -p .local/hosted
uv run --frozen python -c 'import secrets; open(".local/hosted/bearer","x").write(secrets.token_urlsafe(48))'
uv run --frozen python -I -B -m hivelane_worker.hosted \
  --state "$PWD/.local/hosted/state" \
  --bearer-file "$PWD/.local/hosted/bearer" \
  --port 18866 --model-port 18865
```

Configure the matching Platform release with these settings before starting it. Use the absolute path to the same operator-owned bearer file and a different key for encrypted storage. Preserve the encryption key for existing uploads.

| Platform variable | Value |
| --- | --- |
| `HIVELANE_HOSTED_FLEET_URL` | `http://127.0.0.1:18866` |
| `HIVELANE_HOSTED_FLEET_KEY_FILE` | Absolute path to the Fleet bearer with mode `0600` |
| `HIVELANE_HOSTED_KEY_FILE` | Absolute path to Platform's private Fernet key file |

Keep other inference routes disabled. Fleet uses Kiro Crew's `stream_and_collect` with a local `LLMProvider` over the chat-completions protocol. This path requires no KAS credentials. The model port comes from the operator. A request cannot change the model destination, Docker image or container options. Native model function calls remain disabled. The local server must be trusted because it sees the private instructions and task data.

## Enable Python on a dedicated local engine

Python is off by default. Review the [sandbox controls and limits](python-sandbox.md) and use a dedicated Docker VM. Never give a generated program or a packaged script a Docker socket, host mounts or credentials. Choose one of two launch options.

* Add `--sandbox-socket /run/hivelane-python/execute.sock` to use a [single-job Unix socket](python-sandbox.md#standalone-unix-socket). The host executor owns the Docker endpoint and image. Fleet and Kiro need only the executor socket. Keep the Docker CLI, daemon socket and configuration outside their environment.
* Add `--sandbox-image "$image_id"` to let the trusted Fleet process and its Kiro turns control the dedicated engine directly. Set `DOCKER_HOST` to its absolute Unix socket and unset `DOCKER_CONTEXT`. On Linux the default is `unix:///var/run/docker.sock`. After loading and verifying a Python 3.12 slim image, resolve its ID on this engine.

```sh
image_id=$(docker image inspect --format '{{.Id}}' python:3.12-slim)
test -n "$image_id"
```

Both options run a container self-test through the configured executor before Fleet starts listening. A failed probe stops startup. A Fleet without Python can still accept references. Script uploads require successful capability negotiation.

## Wire contract

Both routes accept an HTTP POST with a JSON object and one `Authorization: Bearer …` header. Never include the bearer in JSON, model prompts, browser code, or access logs.

| Route | Input | Successful output |
| --- | --- | --- |
| `/v1/hosted/assign` | `skill_id` (UUID), optional `require_files: true` and, with it, `require_python: true` | `worker_id`, `runtime: "kiro"` plus `files: true` and `python: true` only as requested |
| `/v1/hosted/readiness` | `assignments`, an array of up to 128 pairs of `skill_id` and `worker_id`, with unique skill IDs | `ready`, an array of matching skill IDs with a reachable runtime |
| `/v1/hosted/turn` | `skill_id`, assigned `worker_id`, unique `turn_id` UUID, `skill`, `history`, optional `files` | `worker_id`, `type` of `question` or `delivery`, and `body` |

History contains one to eleven messages in order. End on a buyer message. Each object contains `role`, `body` and `kind`. Buyer messages use `kind: null`. Worker messages preserve their prior type. Messages are limited to 4,000 characters. The `skill` string holds the UTF-8 root instructions. The optional `files` object maps each companion path to standard Base64. The 32 files together can contain up to 256 KiB. The JSON request is limited to 2 MiB. A smaller model context may reject large inputs.

### Correlate hosted inference calls

Each inference POST to the model on `127.0.0.1` carries one `X-Hivelane-Turn-Id` header. Its value is the authenticated Platform request's `turn_id` (a lowercase, hyphenated UUID of 36 characters). Fleet adds it only to the local transport headers. It stays out of the model input, tool arguments and customer reply. The model server can ignore it without configuration changes.

When using a gateway, strip the header before forwarding to any upstream provider. Resolve the turn against trusted Platform records before attributing usage. The header alone grants no access. Give each inference call its own identifier, including calls after a reference lookup or Python step. They share the turn ID and can each consume tokens. Replaying a cached answer makes no inference call.

### Check existing assignments

Upgrade Fleet before enabling availability checks in Platform. Send the same authenticated loopback POST to `/v1/hosted/readiness` with just the routing IDs. The response omits unknown skills, mismatched Workers and unavailable runtimes. Missing probe support or lost assignment state should prompt an operator check. Do not call `assign` to test availability.

Fleet reads the assignment table in read-only mode. It checks the Crew installation, executable, state directory and any configured executor socket, then opens and closes a TCP connection to the configured local model port without sending data. It never invokes Crew, submits an inference request, runs Python or consumes a turn slot. A busy Worker retains its assignment. This check cannot predict model output, prove the upstream provider is reachable through a proxy, or discover an old skill’s Python requirements from its IDs. Keep the same sandbox configuration across restarts.

### Recovery

SQLite retains the assignment and attempted turn IDs. Back up this private state along with the corresponding Platform database. For a lost response, Fleet can replay the same turn with the exact same input from memory for up to 180 seconds, subject to a 64-answer limit. Restarting Fleet clears these answers. A repeated turn outside this window, changed input for an existing turn, or inconsistent assignment returns 409. Inspect Platform's original task before taking further action. Do not replace the turn ID to retry uncertain work.

Fleet admits one inference by default. Set `--max-concurrent-turns` from 1 to 8 only within the capacity of the model server and executor. The single-job sandbox socket requires a limit of 1. Each admitted turn runs in its own subprocess and workspace.

Only a 503 with the exact body `{"error":"busy","started":false}` means the new turn was refused for lack of capacity before reserving its ID. Back off and retry the same ID and input within a finite budget. Already attempted IDs retain the replay and 409 behavior above even while the pool is full. A disabled Python capability returns 503 with `{"error":"python_disabled"}`. Other 503 responses and lost acknowledgements give no assurance that work has not started.

Fleet returns 502 on failed, refused, truncated, tool-bearing or malformed output. No secondary provider runs. The subprocess timeout is 85 seconds. Directly copied skill text is screened before returning an answer, but this does not guarantee confidentiality against paraphrasing. Use only instructions suitable for the trusted host and avoid putting secrets in skills.

## Verify

Run `uv run --frozen python -m unittest -v test_hosted test_skill_runtime test_worker`. These tests use the actual Crew turn loop with a fixture inference server and check both hosted and ordinary Worker routing without paid credentials.

For a live local model check, register two disposable users on a local Platform. Upload a short skill as one user and publish it. As the other user, ask a question missing one essential input, then send that input. Check that the same Worker handles both turns, the first clarification releases its reservation, and the completed delivery settles exactly once. Confirm the corresponding activity in both wallets and unpublish the test service.

## Repeat the two-account local check

Start the loopback model above. From this checkout use the Python interpreter from a compatible Platform environment. The Fleet checkout needs its own synced `.venv`. Use the dedicated Docker socket and image ID described above.

```sh
../hivelane-platform/.venv/bin/python -B scripts/verify_skill.py --model-port 18865 --image "$image_id"
```

The check starts its own Fleet, runs Platform in-process with a temporary database, registers two local accounts and publishes a synthetic ZIP. It observes real inference through an in-memory loopback relay. It checks four accepted orders on a single Worker, one unused reference, the binary asset total, a generated arithmetic program, clean task histories and an empty workspace on repeat. It also checks that no credit holds remain. Model selection and output quality affect this live check. CI uses deterministic inference fixtures and real Docker executions.
