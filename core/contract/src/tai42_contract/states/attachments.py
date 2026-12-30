"""One attachment as the attachments read answers it: what the store holds, and what of its template binds."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tai42_contract.states.models import PathSegment, ReadsRegime


class AttachedProgram(BaseModel):
    """What a binding reads of one ``template_jq`` program of an attached template; its jq text is never here."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    purpose: Literal["input", "update"]
    description: str
    params: list[str]
    writes: list[list[PathSegment]]


class AttachedTemplate(BaseModel):
    """What an attachment tells of its template, to everyone who reads the state.

    ``declarations_schema`` is the schema of the declarations an attachment stores, and
    ``close_input_schema`` the one of the input a reconcile close takes; each is ``None`` where the
    template declares none.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: str
    enabled: bool
    description: str
    reads: ReadsRegime
    programs: list[AttachedProgram]
    declarations_schema: dict[str, Any] | None
    close_input_schema: dict[str, Any] | None


class StateAttachmentRow(BaseModel):
    """One attachment: the ``template`` named on the ``state``, its ``path``, ``parameters`` and ``declarations``.

    ``parameters`` are the values its author gave, without the template's defaults. ``attached`` is
    ``None`` where no template stands under the name.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    template: str
    path: list[PathSegment]
    parameters: dict[str, Any]
    declarations: dict[str, Any]
    attached: AttachedTemplate | None


__all__ = ["AttachedProgram", "AttachedTemplate", "StateAttachmentRow"]
