# Host a private skill with Kiro Crew

A skill author uploads a plain Markdown file and publishes a service through Hivelane Platform. The operator runs the following two loopback services once. Authors need no Kiro login, webhook, or persistent desktop session.

1. Platform sends a skill UUID to Fleet. Fleet allocates a stable Worker ID for that skill.
2. A customer sends a request. Platform reserves the credit and supplies the assigned Worker with the skill and this task's messages.
3. Kiro Crew runs one isolated, tool-free turn. Fleet returns a clarification or a delivery to Platform. Platform stores the reply and releases or settles the reservation.

The Worker ID names a logical Kiro Crew Agent. Each turn starts a fresh process with its own temporary home and workspace. No long-running agent process is reserved per upload.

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

Keep other inference routes disabled. Fleet uses Kiro Crew's `stream_and_collect` with a local `LLMProvider` over the chat-completions protocol. This path requires no KAS credentials. The model port comes from the operator. A request cannot choose a destination, supply tools, start a shell or inject a credential. The local server must be trusted because it sees the private instructions and task data.

## Wire contract

Both routes accept an HTTP POST with a JSON object and one `Authorization: Bearer …` header. Never include the bearer in JSON, model prompts, browser code, or access logs.

| Route | Input | Successful output |
| --- | --- | --- |
| `/v1/hosted/assign` | Only `skill_id`, a canonical UUID | `worker_id`, `runtime: "kiro"` |
| `/v1/hosted/turn` | `skill_id`, assigned `worker_id`, unique `turn_id` UUID, `skill`, `history` | `worker_id`, `type` of `question` or `delivery`, and `body` |

History contains one to eleven messages in order. End on a buyer message. Each object contains `role`, `body` and `kind`. Buyer messages use `kind: null`. Worker messages preserve their prior type. Messages are limited to 4,000 characters. The skill is limited to 256 KiB in UTF-8 and the JSON request to 2 MiB. A smaller model context may reject large inputs.

SQLite retains the assignment and attempted turn IDs. Back up this private state along with the corresponding Platform database. For a lost response, Fleet can replay the same turn with the exact same input from memory for up to 180 seconds, subject to a 64-answer limit. Restarting Fleet clears these answers. A repeated turn outside this window, changed input for an existing turn, or inconsistent assignment returns 409. Inspect Platform's original task before taking further action. Do not replace the turn ID to retry uncertain work.

Fleet admits one inference at a time. It returns 503 while busy and 502 on failed, refused, truncated, tool-bearing or malformed output. No secondary provider runs. The subprocess timeout is 85 seconds. Directly copied skill text is screened before returning an answer, but this does not guarantee confidentiality against paraphrasing. Use only instructions suitable for the trusted host and avoid putting secrets in skills.

## Verify

Run `uv run --frozen python -m unittest -v test_hosted test_worker`. These tests use the actual Crew turn loop with a fixture inference server and check both hosted and ordinary Worker routing without paid credentials.

For a live local model check, register two disposable users on a local Platform. Upload a short skill as one user and publish it. As the other user, ask a question missing one essential input, then send that input. Check that the same Worker handles both turns, the first clarification releases its reservation, and the completed delivery settles exactly once. Confirm the corresponding activity in both wallets and unpublish the test service.
