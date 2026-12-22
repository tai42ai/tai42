"""A host command left no capability and no way to gain one, by the host's ``setpriv``."""

from __future__ import annotations

import os
from collections.abc import Sequence

__all__ = ["command_without_capabilities"]


def command_without_capabilities(setpriv: str, argv: Sequence[str]) -> list[str]:
    """``argv`` run by the ``setpriv`` at ``setpriv`` with no capability and no way to gain one; its ids are kept.

    Only a process running as root has a bounding set to empty: any other's ``setpriv`` lacks the capability
    to, and its command can gain none.
    """
    bounding = ["--bounding-set=-all"] if os.geteuid() == 0 else []
    return [setpriv, *bounding, "--inh-caps=-all", "--ambient-caps=-all", "--no-new-privs", "--", *argv]
