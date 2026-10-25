"""Best-effort BWS wrapper for *optional* cloud ASR credentials.

If BWS fails before launching the engine, run the local engine without it.
If the engine did start, propagate its status; never run it a second time.
No secret values pass through this module's argv, stdout or filesystem.
"""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 3:
        raise SystemExit("expected BWS project and engine command")
    project, *command = args
    with tempfile.TemporaryDirectory(prefix="voice-ime-bws-") as directory:
        marker = Path(directory) / "engine-started"
        script = f": > {shlex.quote(str(marker))}; exec {shlex.join(command)}"
        try:
            result = subprocess.run(
                ["bws", "run", "--project-id", project, "--shell", "bash", "--", script],
                check=False,
            )
            status = result.returncode
        except OSError:
            status = 1
        started = marker.is_file()
    if started:
        return status if status >= 0 else 128 - status
    print("可选云端凭据注入失败；仍启动本地 Qwen。", file=sys.stderr)
    os.execv(command[0], command)
    return 1  # exec never returns


if __name__ == "__main__":
    raise SystemExit(main())
