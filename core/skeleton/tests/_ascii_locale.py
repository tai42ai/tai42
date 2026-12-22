"""A Python child interpreter whose locale encoding is ASCII.

The locale encoding is fixed at interpreter start, so only a child shows what a read or
write that leaves its encoding to the locale does.
"""

from __future__ import annotations

import os
import subprocess
import sys

from tai42_kit.time_testing import WAIT_TIMEOUT_S


def run_python_under_ascii_locale(*args: str) -> subprocess.CompletedProcess[str]:
    """Run ``python *args`` in an ASCII-locale child; its output is decoded as UTF-8."""
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONIOENCODING", "LANG", "LC_CTYPE"}}
    env.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
    return subprocess.run(
        [sys.executable, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=WAIT_TIMEOUT_S,
        check=False,
    )
