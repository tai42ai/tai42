"""A test's process with no capability over the host's files, its ids the suite's.

With no capability, a process gets only what a file's mode bits grant its ids, so a refusal by mode holds for every
user, root included.
"""

from __future__ import annotations

import shutil

from tai42_kit.sandbox.capability_drop import command_without_capabilities

__all__ = ["argv_without_capabilities"]


def argv_without_capabilities(argv: list[str]) -> list[str]:
    """``argv`` run by the host's ``setpriv`` with no capability; a host without ``setpriv`` raises."""
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        raise FileNotFoundError("setpriv is not on this host: a process without capabilities is started by it")
    return command_without_capabilities(setpriv, argv)
