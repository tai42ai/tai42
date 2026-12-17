"""A test's process with no capability over the host's files: one in a user namespace of its own that maps no id.

Its ids stay the host's, so a file's mode bits judge it as they judge the user running the suite, and
no capability it holds in the namespace reaches a host file. A refusal by mode is so the same for
every user, root included.
"""

from __future__ import annotations

import shutil

__all__ = ["argv_without_capabilities"]


def argv_without_capabilities(argv: list[str]) -> list[str]:
    """``argv`` started in a bare user namespace, by the host's ``unshare``; a host without it raises."""
    unshare = shutil.which("unshare")
    if unshare is None:
        raise FileNotFoundError("unshare is not on this host: a process without capabilities is started by it")
    return [unshare, "--user", *argv]
