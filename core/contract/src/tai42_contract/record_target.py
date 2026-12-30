"""What each kind of target a firing record names may carry.

A conversation route, a schedule and a hook name their target as ``(target_kind, target_name)``.
A ``tool`` target takes the tool's arguments, its retry choice and the four parkable-door programs; an ``agent``
or a ``session`` target takes an input and ``start_expr`` alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.tools.retry import RetryLevel

#: How a refusal names a target that runs no tool, by its kind.
NON_TOOL_TARGET_NOUNS: Final = {"agent": "an agent", "session": "a session"}

#: The parkable-door programs only a ``tool`` target may carry, in the mixin's field order.
TOOL_TARGET_ONLY_PROGRAMS: Final = tuple(name for name in ParkableDoorMixin.model_fields if name != "start_expr")


def refuse_another_targets_members(
    record: str,
    door: ParkableDoorMixin,
    target_kind: ConversationTargetKind,
    *,
    shaped: str,
    retry: RetryLevel,
    tool_kwargs: Mapping[str, Any] | None = None,
    session_input: object | None = None,
) -> None:
    """Raise ``ValueError`` where ``record`` sets a member only another kind of target takes.

    ``door`` carries the record's programs, ``retry`` its retry choice, ``tool_kwargs`` and ``session_input`` its tool
    arguments and its input where the record has them. ``record`` names the record as the
    refusal reads it; ``shaped`` is what a tool target's programs shape on that record.
    """
    if target_kind == "tool":
        if session_input is not None:
            raise ValueError(f"{record} targets a tool; input can only be a session's")
        return
    members = [name for name in TOOL_TARGET_ONLY_PROGRAMS if getattr(door, name) is not None]
    if tool_kwargs:
        members.append("tool_kwargs")
    if retry is not RetryLevel.NEVER_REACHED:
        members.append("retry")
    if members:
        raise ValueError(
            f"{record} targets {NON_TOOL_TARGET_NOUNS[target_kind]}; "
            f"{' and '.join(members)} can only shape a tool target's {shaped}"
        )


__all__ = ["NON_TOOL_TARGET_NOUNS", "TOOL_TARGET_ONLY_PROGRAMS", "refuse_another_targets_members"]
