"""The allow-list of one check: each match that is no violation, with the reason, a text file of one entry a line.

An entry is ``allowed <key> -- <why>``. A match found several times under one key carries its count, ``<key> (x3)``.
A key holds no line number, so an edit elsewhere in a file leaves it as it is.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

ALLOW_LISTS = Path("scripts/_whole_repo_checks/allowed")

_LINE = re.compile(r"allowed (?P<key>\S.*?)(?: \(x(?P<count>[1-9]\d*)\))? -- (?P<reason>\S.*)")


class AllowListError(ValueError):
    """An allow-list holds a line that is no entry, or one key twice."""


@dataclass(frozen=True, order=True)
class Violation:
    """One match of a check: its key, the ``path:line`` it stands at, and what it is."""

    key: str
    place: str
    what: str

    def __str__(self) -> str:
        """The match as a check prints it, its key last, in brackets."""
        return f"{self.place}: {self.what} [{self.key}]"


@dataclass(frozen=True)
class Entry:
    """One line of an allow-list."""

    key: str
    count: int
    reason: str

    def __str__(self) -> str:
        """The entry as its line."""
        times = f" (x{self.count})" if self.count > 1 else ""
        return f"allowed {self.key}{times} -- {self.reason}"


def allow_list_file(name: str) -> Path:
    """The repo-relative allow-list of the check ``name``."""
    return ALLOW_LISTS / f"{name}.txt"


def how_to_allow(name: str) -> str:
    """Where and how a match of the check ``name`` that is no violation is allowed."""
    return (
        f"A match that is no violation is allowed in {allow_list_file(name)}: allowed <key> -- <why>, "
        "or for a key found twice: allowed <key> (x2) -- <why>"
    )


def read_allow_list(root: Path, name: str) -> list[Entry]:
    """The entries of the check ``name``, none where it has no file.

    Raises :class:`AllowListError` on a line that is no entry or a repeated key.
    """
    file = allow_list_file(name)
    if not (root / file).exists():
        return []
    entries: dict[str, Entry] = {}
    for number, line in enumerate((root / file).read_text(encoding="utf-8").splitlines(), start=1):
        match = _LINE.fullmatch(line)
        if match is None:
            raise AllowListError(f"{file}:{number}: not 'allowed <key> -- <reason>': {line!r}")
        entry = Entry(match["key"], int(match["count"] or 1), match["reason"])
        if entry.key in entries:
            raise AllowListError(f"{file}:{number}: the key {entry.key!r} is allowed twice")
        entries[entry.key] = entry
    return list(entries.values())


def not_allowed(violations: Sequence[Violation], entries: Iterable[Entry]) -> list[Violation]:
    """The violations whose key is found more often than ``entries`` allow, sorted.

    Every place of such a key is among them, since nothing tells which of its matches the entry is for.
    """
    allowed = {entry.key: entry.count for entry in entries}
    found = Counter(violation.key for violation in violations)
    return sorted(violation for violation in violations if found[violation.key] > allowed.get(violation.key, 0))


def gone_lines(name: str, violations: Iterable[Violation], entries: Iterable[Entry]) -> list[str]:
    """The report of each entry of the check ``name`` whose match the tree no longer holds, or holds less often."""
    found = Counter(violation.key for violation in violations)
    return [
        f"gone: {entry} "
        + (
            f"(found x{found[entry.key]}: correct its count in {allow_list_file(name)})"
            if found[entry.key]
            else f"(remove it from {allow_list_file(name)})"
        )
        for entry in entries
        if found[entry.key] < entry.count
    ]
