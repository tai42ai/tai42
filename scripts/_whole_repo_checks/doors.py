"""The report of the doors that lack a guard, with one allow-list for every behaviour whose doors are tested."""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path

from _whole_repo_checks.allow_list import Violation, gone_lines, how_to_allow, not_allowed, read_allow_list

_ALLOW_LIST = "doors"


class DoorBehaviour(StrEnum):
    """A behaviour the repository claims for every door of a kind; it opens the key of each of its doors."""

    ROUTE_SEAM = "route-seam"
    PUBLIC_ROUTE_AUTH = "public-route-auth"
    SERVED_APP_LIMITS = "served-app-limits"
    ERROR_ENVELOPE = "error-envelope"
    COMMAND_ERRORS = "command-errors"
    TOOL_CALL_SEAM = "tool-call-seam"
    BACKEND_JOB_SEAM = "backend-job-seam"
    PARKABLE_RUN_SEAM = "parkable-run-seam"
    ANSWER_CHECK = "answer-check"
    JQ_LIBRARY_WRITES = "jq-library-writes"
    CHANNEL_FORM_CHECK = "channel-form-check"
    FORM_DATE_RULES = "form-date-rules"

    def unguarded(self, door: str, place: str, what: str) -> Violation:
        """The violation of ``door``, standing at ``place``, that lacks this behaviour's guard."""
        return Violation(f"{self}: {door}", place, what)


def door_report(root: Path, behaviour: DoorBehaviour, violations: Sequence[Violation]) -> str:
    """The report of each unguarded door that is not allowed, and of each allowed one the tree no longer holds.

    ``violations`` are all of the behaviour's unguarded doors.

    Raises :class:`ValueError` on an entry whose key opens with no known behaviour, since no test would judge it.
    """
    entries = read_allow_list(root, _ALLOW_LIST)
    own = [entry for entry in entries if DoorBehaviour(entry.key.partition(": ")[0]) is behaviour]
    doors = [str(violation) for violation in not_allowed(violations, own)]
    if doors:
        doors.append(how_to_allow(_ALLOW_LIST))
    return "\n".join([*doors, *gone_lines(_ALLOW_LIST, violations, own)])
