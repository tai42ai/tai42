"""One whole-repository check: what finds its violations, and its run."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from _whole_repo_checks.allow_list import Violation, gone_lines, how_to_allow, not_allowed, read_allow_list


@dataclass(frozen=True)
class Check:
    """A check of the repository.

    ``name`` names it on the command line and names its allow-list. ``find`` returns every violation of the tree at the
    root it is given, allowed or not. ``remedy`` tells the author of a violation what to do about it.
    """

    name: str
    find: Callable[[Path], list[Violation]]
    remedy: str


def run_check(check: Check, root: Path) -> bool:
    """Judge the tree at ``root`` and print the result.

    ``False`` when the tree holds a violation that is not allowed, or the allow-list an entry whose match is gone.
    """
    entries = read_allow_list(root, check.name)
    found = check.find(root)
    violations = not_allowed(found, entries)
    gone = gone_lines(check.name, found, entries)
    for line in [*violations, *gone]:
        print(line)
    if violations:
        print(f"{check.name}: {check.remedy}")
        print(how_to_allow(check.name))
    passed = not violations and not gone
    print(
        f"{check.name}: {'passed' if passed else 'FAILED'}, {len(violations)} found, {len(gone)} gone, "
        f"{len(entries)} allowed"
    )
    return passed
