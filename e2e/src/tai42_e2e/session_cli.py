"""What the e2e sets drive ``tai session`` with: the command run or driven as a seeded key, and its table read back."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_driving import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import RunningTai, run_tai, running_tai


@dataclass(frozen=True)
class SessionCli:
    """``tai session`` against the server at ``origin`` as ``key``, its home and its cwd ``cwd``."""

    origin: str
    key: SeededKey
    cwd: Path

    def run(self, *args: str, json_flag: bool = False, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        """``tai session <args...>`` run to its end."""
        return run_tai(self.origin, self.key.token, self.cwd, "session", *args, json_flag=json_flag, stdin=stdin)

    def printed(self, *args: str, json_flag: bool = False, stdin: str | None = None) -> str:
        """What ``tai session <args...>`` prints on stdout, its exit clean."""
        ended = self.run(*args, json_flag=json_flag, stdin=stdin)
        assert ended.returncode == 0, f"exit {ended.returncode}; stderr: {ended.stderr}"
        return ended.stdout

    def refused(self, *args: str) -> str:
        """What ``tai session <args...>`` prints on stderr, its exit ``1`` and its stdout empty."""
        ended = self.run(*args)
        assert (ended.returncode, ended.stdout) == (1, ""), ended
        return ended.stderr

    def attached(self, session_id: str, *options: str, json_flag: bool = False) -> AbstractContextManager[RunningTai]:
        """``tai session attach <session_id>`` running at a terminal."""
        return running_tai(
            self.origin, self.key.token, self.cwd, "session", "attach", session_id, *options, json_flag=json_flag
        )


def person_cli(stack: TaiStack, uniq: Callable[[str], str], cwd: Path) -> tuple[ApiClient, SessionCli]:
    """One person's client and their ``tai session``, both acting through a seeded key of their own."""
    key = person_key(stack, uniq)
    return key.api(stack.base_url()), SessionCli(stack.base_url(), key, cwd)


def table_rows(printed: str) -> list[dict[str, str]]:
    """The rows of a table the CLI printed, each its cells by their column, read at the columns' places."""
    header, rule, *lines = printed.splitlines()
    places = [found.span() for found in re.finditer("-+", rule)]
    return [{header[start:end].strip(): line[start:end].strip() for start, end in places} for line in lines]


__all__ = ["SessionCli", "person_cli", "table_rows"]
