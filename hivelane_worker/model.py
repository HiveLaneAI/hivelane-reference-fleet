"""Isolate each Kiro Worker turn from host-side credentials."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).with_name("kiro_turn.py")
if not SCRIPT.exists():  # Source checkout.
    SCRIPT = SCRIPT.parent.parent / SCRIPT.name


def model_turn(messages, state, _request_id):
    # The model subprocess receives neither the Platform token nor operator secrets.
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "TMPDIR", "LANG", "KIROCREW_HOME")
        if k in os.environ
    }
    with tempfile.TemporaryDirectory(prefix="turn-", dir=state) as temp:
        workspace = Path(temp).resolve() / "work"
        workspace.mkdir()
        kiro_home = workspace.parent / "kiro"
        kiro_home.mkdir(mode=0o700)
        env.update(KIRO_HOME=str(kiro_home), KIROCREW_WORKSPACE=str(workspace))
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            cwd=workspace,
            env=env,
            check=False,
            input=json.dumps(messages),
            capture_output=True,
            text=True,
            timeout=215,
        )
    if result.returncode:
        raise RuntimeError(
            "Kiro turn failed; inspect Kiro sign-in and the request before retrying"
        )
    return json.loads(result.stdout)


def typed_reply(output):
    """An ambiguous model answer must never silently become a paid result."""
    if (
        not isinstance(output, dict)
        or set(output) != {"type", "body"}
        or output["type"] not in ("question", "delivery")
        or not isinstance(output["body"], str)
        or not 0 < len(output["body"].strip()) <= 4000
        or "\0" in output["body"]
    ):
        raise ValueError("Kiro returned an invalid reply")
    output["body"].encode("utf-8", errors="strict")
    return output["type"], output["body"].strip()
