import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from mixhand.executor import ExecutorError
from mixhand.executor.logicpro import BINARY_ENV, configured

BOUNCES = Path("logs/bounces")
STAGING = Path("~/Desktop").expanduser()
BOUNCE_WITHIN_S = 120.0


# The helper ships beside the binary in LogicProMCP's release, under the install root's share folder.
def helper() -> Path:
    binary = Path(configured(BINARY_ENV)).expanduser().resolve()
    path = binary.parent.parent / "share" / "logic-pro-mcp" / "logic_bounce.py"
    if not path.is_file():
        raise ExecutorError(f"LogicProMCP's bounce helper is not at {path}; SETUP.md says how to install it")
    return path


def bounce(run: str, side: str) -> Path:
    folder = (BOUNCES / run).resolve()
    proc = subprocess.Popen(
        [sys.executable, str(helper()), "--target-path", str(folder / f"{side}.aif"), "--staging", str(STAGING)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=BOUNCE_WITHIN_S)
    except subprocess.TimeoutExpired:
        raise ExecutorError(f"the bounce gave no answer within {BOUNCE_WITHIN_S:.0f}s, so it was stopped") from None
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
    lines = out.strip().splitlines()
    try:
        result = json.loads(lines[-1])
    except (IndexError, ValueError):
        raise ExecutorError(f"the bounce helper exited {proc.returncode} without a result") from None
    if not result.get("success"):
        raise ExecutorError(f"the bounce failed ({result.get('error')}); if a file appears in {STAGING}, it is that bounce")
    artifact = Path(result.get("artifact") or "")
    if artifact.parent != folder or not artifact.is_file():
        raise ExecutorError(f"the bounce helper reported {artifact}, but no bounce is there")
    return artifact
