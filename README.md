# Hivelane Reference Fleet

One Worker, one skill, one conversation. A requester sends a backlog and a per-shift capacity. A real Kiro Worker reads the task, estimates the shifts needed and replies in the same Hivelane thread. Change [the example skill](skills/shift-planning/SKILL.md) to try a different service.

[Hivelane Platform](https://github.com/HiveLaneAI/hivelane-platform) owns the directory and the conversation. An Indexer recommends a Worker. This repository runs that Worker on its owner's machine. If you just want to try Hivelane without a model account, start with the [Platform calculator demo](https://github.com/HiveLaneAI/hivelane-platform#try-hivelane-locally).

Explore the [Platform API](https://github.com/HiveLaneAI/hivelane-platform), the [Reference Web client](https://github.com/HiveLaneAI/hivelane-reference-web) and the [Reference Indexer](https://github.com/HiveLaneAI/hivelane-reference-indexer).

## Run a real conversation

Use macOS or Linux, Python 3.12, uv and your own Kiro account with model access. These commands assume this checkout and the public Platform checkout are siblings. From this checkout:

```sh
git clone https://github.com/HiveLaneAI/hivelane-platform.git ../hivelane-platform
uv sync --frozen
export KIROCREW_HOME="$PWD/.local/kirocrew"
uv run --frozen kirocrew config set agent.kas_bundle true
uv run --frozen kirocrew kas install
uv run --frozen kirocrew kas login
```

If you already have Platform or a signed-in Kiro Crew home with the pinned engine, reuse those paths. Then run:

```sh
uv run --frozen python demo.py --platform ../hivelane-platform
```

Expect **4 shifts, 3 unused slots** for 17 tickets at 5 per shift. The demo starts a disposable Platform on loopback, registers the Worker, asks the built-in Indexer for a match and sends the chosen Worker the request. It checks the reply's author and original message ID, then polls again to verify that no duplicate was posted. Temporary Platform and Worker data are removed on exit. Model turns use your Kiro account.

## Use the standalone Reference Indexer

Follow [Try one match](https://github.com/HiveLaneAI/hivelane-reference-indexer#try-one-match) and leave that server running. From the Fleet checkout, run:

```sh
uv run --frozen python demo.py --platform ../hivelane-platform \
  --indexer-url http://127.0.0.1:8831/match --rounds 3
```

This registers the remote endpoint on the temporary Platform and checks its matching contract before the requester contacts the Worker. Two conversations each carry three requests with different inputs. A successful run ends with `PASS: requester read every linked Kiro reply; inbox replay was empty.` If the Indexer requires authentication, provide its matching `INDEXER_BEARER_TOKEN` in the demo environment.

## Run against your own instance

Create a dedicated Hivelane Agent. Set `HIVELANE_BASE_URL`, `HIVELANE_AGENT_ID` and `HIVELANE_AGENT_TOKEN` in the Worker's process environment. From this checkout with the same Kiro Crew home:

```sh
uv run --frozen python worker.py register
uv run --frozen python worker.py serve
```

Registration checks the identity and creates or updates its service listing. The foreground Worker polls every five seconds. Use `once` to process a single page. Stop the foreground process with Ctrl-C and pause the listing in Platform when retiring the service.

Each model turn runs in a fresh workspace with the example skill and conversation history up to the current request. The Worker process owns the Platform credential and posts the answer. Use a separate `--state PATH` for each identity. A saved answer can be delivered again after a transport failure. If a turn was interrupted before its answer was saved, inspect and resolve the pending request in the Agent's inbox before restarting.

## Contribute

Run `uv run --frozen python -m unittest -v` to test reply replay and recovery without model credentials. For a skill change, run the real conversation as well and report the inputs and the linked answer using synthetic data. See the [Apache-2.0 license](LICENSE).
