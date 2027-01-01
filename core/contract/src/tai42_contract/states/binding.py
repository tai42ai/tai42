"""The one door-layer state BINDING shape, identical on every runnable definition.

A binding is OPTIONAL on a preset, a channel route, a hook and a schedule; it attaches one
or more states to a run and, for each, injects template-input values into the run's input
BEFORE the dispatch and applies template/custom updates AFTER it. The SAME document is
re-applied per binding site by a consumer. Tools stay PURE — they never see
the binding; the door applies it around them at the shared dispatch chokepoint.

The SHAPE lives here: every authored jq slot is a
:class:`~tai42_contract.template.TemplatedText` — inline ``content`` or a stored ``id`` — that
the binding door RENDERS to its jq program before compiling/evaluating it; the render never
runs inside a model validator. The resolve/merge/apply seam and the save-time
validate-and-attach live in the skeleton, and the wire shape mirrors the Studio api-client
``stateBinding`` schema exactly.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, GetPydanticSchema, model_validator

from tai42_contract.ownership.record import PrincipalId
from tai42_contract.states.models import STATE_NAME_RE, StateSubject
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, TemplatedText, expression_annotation

# The key under which the platform sets the reply's first announced delivery status on the input of an
# ``on: "outcome"`` update's program.
OUTCOME_STATUS_KEY = "status"


def outcome_program_refusal(declared: Sequence[str]) -> str | None:
    """Why a program declaring ``declared`` params cannot take a write on the reply's outcome; ``None`` when it can.

    A program declaring no params accepts any input; one declaring params is given the outcome
    under :data:`OUTCOME_STATUS_KEY`, so it must declare that key.
    """
    if declared and OUTCOME_STATUS_KEY not in declared:
        return (
            f"declares params {list(declared)} but not {OUTCOME_STATUS_KEY!r}, which the platform sets on the "
            "reply's outcome"
        )
    return None


def outcome_input_params(declared: Sequence[str]) -> list[str]:
    """The declared params a write on the reply's outcome carries in its own input: all but the outcome key."""
    return [name for name in declared if name != OUTCOME_STATUS_KEY]


class StateInjection(BaseModel):
    """One input injection placed into the run input under ``into`` before the dispatch.

    Exactly one source is set: ``template_jq`` names an ``input``-purpose template jq
    (``name`` or ``<template>.<name>``) evaluated over the record, or ``jq`` is a templated
    text rendering to a custom program over the record (its ``.``) with the run input bound as
    ``$input``. ``params`` (only beside ``template_jq``) is a templated text rendering to a jq
    over the run input (its ``.``) that produces the named program's ``$params`` object; the
    variables in scope are those the binding's runtime binds for its slots. It is present exactly
    when the named program declares params; a program that declares none takes ``{}``. ``into`` IS
    the adapter for an
    injection — the run-input field the value lands under. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    template_jq: str | None = None
    jq: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="injection jq",
                    blurb="the attached record's subtree, or {} when no record exists yet",
                    variables=[("input", "the run input the dispatch is about to run on", {"value": 2})],
                    returns="the value placed into the run input at 'into'",
                    sample={"count": 3},
                )
            }
        ),
    ] = None
    params: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="injection params",
                    blurb="the run input the dispatch is about to run on",
                    returns="the named template_jq program's $params object, carrying exactly its declared params",
                    sample={"value": 2},
                )
            }
        ),
    ] = None
    into: str = Field(min_length=1)

    @model_validator(mode="after")
    def _exactly_one_source(self) -> StateInjection:
        if (self.template_jq is None) == (self.jq is None):
            raise ValueError("an injection sets exactly one of 'template_jq' or 'jq'")
        if self.params is not None and self.template_jq is None:
            raise ValueError(
                "an injection sets 'params' only with 'template_jq' — a custom 'jq' reads the run input as $input"
            )
        return self


class StateUpdate(BaseModel):
    """One update applied through the store after the dispatch.

    Exactly one source is set: ``template_jq`` names an ``update``-purpose template jq
    (``name`` or ``<template>.<name>``) whose ``.input`` object the optional ``adapter`` (a
    templated text rendering to a jq over the tool output, its ``.``, with the run input bound
    as ``$input``) shapes from the run's output/input; or ``jq`` is a templated text rendering
    to a custom program over the tool output (its ``.``) with the run input bound as ``$input``
    and the record as ``$record``, authoring the whole op batch itself (a custom update carries
    no adapter). ``op_id`` is an optional templated text rendering to an idempotency-key
    expression.

    ``on`` says when the update applies. ``result`` (the default) applies it over the run's result
    after a clean terminal. ``outcome`` holds it until the conversation turn's reply reaches its
    first announced delivery status, then applies it with that status set on the program's input
    object under :data:`OUTCOME_STATUS_KEY`; it names a ``template_jq`` program, and its input must
    be an object that does not carry that key itself. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    template_jq: str | None = None
    jq: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="custom update jq",
                    blurb="the run's output the update runs after",
                    variables=[
                        ("input", "the run input the dispatch ran on", {"value": 2}),
                        ("record", "the attached record's subtree, or {} when no record exists yet", {"count": 3}),
                    ],
                    returns="the op batch (a list of ops) applied to the record",
                    sample={"ok": True},
                )
            }
        ),
    ] = None
    adapter: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="update adapter",
                    blurb="the run's output the update runs after",
                    variables=[("input", "the run input the dispatch ran on", {"value": 2})],
                    returns="the template program's '.input' object",
                    sample={"ok": True},
                )
            }
        ),
    ] = None
    op_id: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="op_id expression",
                    blurb="the run's output the update runs after",
                    variables=[("input", "the run input the dispatch ran on", {"value": 2})],
                    returns="a string idempotency key, or null for no key",
                    sample={"ok": True},
                )
            }
        ),
    ] = None
    on: Literal["result", "outcome"] = "result"

    @model_validator(mode="after")
    def _exactly_one_source(self) -> StateUpdate:
        if (self.template_jq is None) == (self.jq is None):
            raise ValueError("an update sets exactly one of 'template_jq' or 'jq'")
        if self.jq is not None and self.adapter is not None:
            raise ValueError(
                "a custom-jq update carries no 'adapter' — it authors the batch over the tool output "
                "(its .) with $input and $record bound"
            )
        if self.on == "outcome" and self.template_jq is None:
            raise ValueError(
                f"an update with 'on': 'outcome' names a 'template_jq' program — the platform sets the reply's "
                f"delivery status on that program's input as {OUTCOME_STATUS_KEY!r}"
            )
        return self


class StateAttach(BaseModel, frozen=True, extra="forbid"):
    """One state attached by a binding.

    Carries the ``state`` name, the ``templates`` to attach on it (attach-on-use, idempotent at save),
    an optional ``subject_expr`` (a templated text rendering to a jq over the run input → a full subject
    object or the record KEY, its scope taken from the ambient door context and its kind from the state's
    declared subject kind; absent, the subject is the ambient door context's candidate of the state's
    declared subject kind), an optional ``scope_expr`` (a templated text rendering to a BOOLEAN predicate
    over the run input evaluated first — ``false`` skips this state for the run, a non-boolean is a loud
    error, absent engages), and the ordered ``input_injections`` / ``updates``. Frozen.
    """

    state: str
    templates: list[str] = Field(default_factory=list[str])
    subject_expr: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="subject expression",
                    blurb="the run input the dispatch is about to run on",
                    returns=(
                        "a full subject object {target_kind, target_name, kind, key}, or a bare key string — "
                        "absent, the ambient candidate of the state's declared subject kind"
                    ),
                    sample={"account_id": "acct_42"},
                )
            }
        ),
    ] = None
    scope_expr: Annotated[
        TemplatedText | None,
        Field(
            json_schema_extra={
                EXPRESSION_ANNOTATION_KEY: expression_annotation(
                    label="scope expression",
                    blurb="the run input the dispatch is about to run on",
                    returns="a boolean — false skips this state for the run, true (or absent) engages it",
                    sample={"account_id": "acct_42"},
                )
            }
        ),
    ] = None
    input_injections: list[StateInjection] = Field(default_factory=list[StateInjection])
    # A read-only sequence to a subclass, which may narrow its items; read and refused as the lists beside it.
    updates: Annotated[
        Sequence[StateUpdate], GetPydanticSchema(lambda _source, handler: handler(list[StateUpdate]))
    ] = Field(default_factory=list[StateUpdate])

    @model_validator(mode="after")
    def _check_state_name(self) -> StateAttach:
        if not STATE_NAME_RE.fullmatch(self.state):
            raise ValueError(f"state name {self.state!r} must match {STATE_NAME_RE.pattern}")
        return self


class StateBinding(BaseModel):
    """The optional binding a door carries: one or more :class:`StateAttach` entries. Frozen.

    The same shape is stored on ``PresetBody``/``PresetSeed``, ``TargetConversationConfig``,
    ``HookRegister`` and ``ScheduleCreate``, deposited on ``ToolInvocation`` through the
    ambient dispatch context, and re-applied per binding site by a consumer.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    states: list[StateAttach] = Field(min_length=1)


class SettledUpdate(BaseModel):
    """One ``update`` a run's end makes, and whose it is: exactly one of ``preset`` and ``owner`` is set.

    ``preset`` is the preset whose own binding holds it: the stored texts it names are used with the right of the
    preset's owner, as the preset's record stands then. ``owner`` is the principal a door's update belongs to, as it
    stood when the run started. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    update: StateUpdate
    preset: str | None = None
    owner: PrincipalId | None = None

    @model_validator(mode="after")
    def _one_of_preset_and_owner(self) -> SettledUpdate:
        if (self.preset is None) == (self.owner is None):
            raise ValueError("a settled update carries exactly one of preset and owner")
        return self


class SettledAttach(BaseModel):
    """What the updates of one attach write in one run: the ``updates`` and the record they go to.

    ``subject`` is the record the attach's injections read, settled from the run input as it stood before any
    injection. An attach whose ``scope_expr`` skipped the run has none. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: str
    subject: StateSubject
    updates: list[SettledUpdate]


__all__ = ["SettledAttach", "SettledUpdate", "StateAttach", "StateBinding", "StateInjection", "StateUpdate"]
