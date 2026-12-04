"""Running the real ``tai`` console script against a booted server, as an operator drives it.

Auth rides ``TAI_API_KEY`` (the CLI's env-var key path); a clean child env (venv-first PATH, no inherited config) and
a neutral cwd keep the invocation reproducible: the CLI's boot ``.env`` load finds no ``.env`` there, so only
``--server`` and the key resolve.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from tai42_e2e.binaries import tai_bin


def run_tai(
    origin: str, token: str, cwd: Path, *args: str, json_flag: bool = True, tai: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``tai --server <origin> [--json] <args...>`` as ``token``'s caller, in ``cwd``.

    ``tai`` is the console script run, the active venv's by default; its own directory leads PATH.
    """
    binary = Path(tai_bin()) if tai is None else tai
    env = {
        "PATH": os.pathsep.join([str(binary.parent), "/usr/local/bin", "/usr/bin", "/bin"]),
        "HOME": str(cwd),
        "TAI_API_KEY": token,
    }
    argv = [str(binary), "--server", origin, *(["--json"] if json_flag else []), *args]
    return subprocess.run(argv, env=env, cwd=str(cwd), capture_output=True, text=True, timeout=90)


__all__ = ["run_tai"]
