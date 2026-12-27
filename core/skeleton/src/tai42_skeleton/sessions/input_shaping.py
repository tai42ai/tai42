"""The shaped input: what an input's turn is handed, ``{text, attachments, unseen}``, every file a media id.

A start program builds the whole input; each attachment it builds is a media id or the served reference of one.
"""

from __future__ import annotations

from typing import cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tai42_contract.agent_kinds import MemoryRole
from tai42_contract.sessions import MediaRef
from tai42_kit.interactions.start_program import StartProgramError

from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.runs.recorded_values import row_value


class ShapedLine(BaseModel):
    """One thread line the turn is handed before its input: who said it, its text, its files by their media ids."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: MemoryRole
    content: str
    attachments: list[MediaRef] = Field(default_factory=list[MediaRef])


class ShapedInput(BaseModel):
    """The input a turn is handed: its text, its files by their media ids, and the lines handed before it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str | None = None
    attachments: list[MediaRef] = Field(default_factory=list[MediaRef])
    unseen: list[ShapedLine] = Field(default_factory=list[ShapedLine])


def _media_id(ref: object) -> object:
    """A built attachment as a media id: a served reference read as the id it serves, anything else as it is."""
    if isinstance(ref, str):
        return deployment_media_id(ref) or ref
    return ref


def _with_media_ids(member: object) -> object:
    """``member`` (the built input or one of its lines) with each attachment of a list of them read as a media id."""
    if not isinstance(member, dict):
        return member
    fields = cast("dict[str, object]", member)
    attachments = fields.get("attachments")
    if not isinstance(attachments, list):
        return fields
    return fields | {"attachments": [_media_id(ref) for ref in cast("list[object]", attachments)]}


def program_built_input(built: object) -> ShapedInput:
    """The input a start program ``built``.

    One of another shape, or one the store refuses, raises :class:`StartProgramError`.
    """
    if isinstance(built, dict):
        lines = cast("dict[str, object]", built).get("unseen")
        if isinstance(lines, list):
            built = cast("dict[str, object]", built) | {
                "unseen": [_with_media_ids(line) for line in cast("list[object]", lines)]
            }
    try:
        shaped = ShapedInput.model_validate(_with_media_ids(built))
    except ValidationError as exc:
        raise StartProgramError(f"start_expr built an input of another shape: {exc}") from exc
    try:
        row_value(shaped.model_dump(mode="json"))
    except ValueError as exc:
        raise StartProgramError(f"start_expr built an input the store refuses: {exc}") from exc
    return shaped


__all__ = ["ShapedInput", "ShapedLine", "program_built_input"]
