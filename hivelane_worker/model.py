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
    answer = json.loads(result.stdout)
    if not isinstance(answer, str) or not 0 < len(answer.strip()) <= 4000:
        raise RuntimeError("Kiro returned an invalid reply")
    return answer
