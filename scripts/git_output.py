"""Run git for a release script and return what it printed.

Stdlib only.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# A hung git fails loudly instead of stalling the script.
_GIT_TIMEOUT_S = 120


def git_output(args: list[str], cwd: Path | None) -> str:
    """The standard output of ``git <args>`` run in ``cwd``; a non-zero exit raises ``CalledProcessError``."""
    return subprocess.run(  # noqa: S603 - git alone, its arguments given by the release scripts
        ["git", *args],  # noqa: S607 - the git on the script's PATH
        check=True,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=_GIT_TIMEOUT_S,
    ).stdout
