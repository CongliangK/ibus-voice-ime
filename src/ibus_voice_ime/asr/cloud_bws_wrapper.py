"""Bounded, best-effort credential retrieval before starting the local engine.

BWS runs only a credential exporter, NEVER the engine. Its entire process group
is reclaimed before exec, so the credential deadline cannot kill a live engine.
Secrets travel only through a private pipe and the engine environment, not argv,
logs or temporary files. BWS diagnostics are untrusted and never forwarded.
"""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys

from ibus_voice_ime import config


DEFAULT_TIMEOUT = 2.0
MAX_TIMEOUT = 10.0


def credential_timeout() -> float:
    """Environment-only seconds, 0.1..10; invalid/nonfinite values use 2s."""
    try:
        value = float(os.environ.get("VOICE_IME_OPTIONAL_BWS_TIMEOUT", DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return value if math.isfinite(value) and 0.1 <= value <= MAX_TIMEOUT else DEFAULT_TIMEOUT


def _credential(project: str, name: str) -> str:
    # Name is validated and passed as an argument, never interpolated as code.
    exporter = "import json,os,sys; print(json.dumps(os.environ.get(sys.argv[1], '')))"
    script = shlex.join([sys.executable, "-c", exporter, name])
    proc = None
    cancellation_signals = (signal.SIGTERM, signal.SIGINT)
    previous_handlers = {sig: signal.getsignal(sig) for sig in cancellation_signals}

    def cancel(signum, _frame):
        # Python's default SIGTERM bypasses finally; convert cancellation into
        # orderly unwinding while the credential-only process group exists.
        raise SystemExit(128 + signum)

    for sig in cancellation_signals:
        signal.signal(sig, cancel)
    try:
        proc = subprocess.Popen(
            ["bws", "run", "--project-id", project, "--shell", "bash", "--", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        output, _ = proc.communicate(timeout=credential_timeout())
        if proc.returncode != 0:
            return ""
        value = json.loads(output)
        return value if isinstance(value, str) and value.strip() and "\x00" not in value else ""
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
    finally:
        # Finish reaping even if cancellation is repeated during cleanup.
        for sig in cancellation_signals:
            signal.signal(sig, signal.SIG_IGN)
        try:
            if proc is not None:
                # Also reclaim descendants on success/failure, including a
                # stalled exporter. No engine has been launched in this group.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
        finally:
            # Exec must inherit the caller's dispositions, not this short-lived
            # credential cancellation policy (notably SIG_IGN survives exec).
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 3:
        raise SystemExit("expected BWS project and engine command")
    project, *command = args
    name = config.env_str("VOICE_IME_SILICONFLOW_API_KEY_SECRET", "SILICONFLOW_API_KEY")
    if name and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        key = _credential(project, name)
        if key:
            os.environ[name] = key
        else:
            print("可选云端凭据获取失败或超时；仍启动本地 Qwen。", file=sys.stderr)
    os.execv(command[0], command)
    return 1  # exec never returns


if __name__ == "__main__":
    raise SystemExit(main())
