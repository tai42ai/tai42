"""What a unit holds for the reply's outcome: writes and calls checked at hold, written as one awaiting row per turn.

A conversation turn's unit may hold ``update``-purpose ``template_jq`` writes and deferred calls
whose input the reply's first announced delivery status completes, under
:data:`~tai42_contract.states.OUTCOME_STATUS_KEY`. Each held write is checked as far as its
incomplete input allows — the state, the subject, the program and its declared params with the
outcome key counted as present — and is never projected; it is applied as written once the status
is set. A held call is captured with the caller's identity, state context, run attribution and
trace, as a deferred call is. A write without an ``op_id`` is keyed on the turn and the write
itself, so a re-driven turn that holds the same writes again applies them once. A turn that parks
settles them on the record that carries its reply; while it is parked they hold nothing up, and a
read of their subject sees the record without them.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tai42_contract.states import OUTCOME_STATUS_KEY
from tai42_contract.states.errors import OutcomeWriteRefusedError

from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.outbox.calls import deferred_call_kind
from tai42_skeleton.states.outbox.keys import subject_keys_of
from tai42_skeleton.states.outbox.models import OutboxCall, OutboxItem

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from tai42_contract.states.models import StateBatchWrite, StateContext

    from tai42_skeleton.states.service.base import _StatesServiceBase
    from tai42_skeleton.states.store.base import ApplyEntry

    ApplyContextOf = Callable[[str], Awaitable[tuple[int, list[str], ApplyEntry]]]


@dataclass(slots=True)
class HeldOutcomeSet:
    """Everything one unit holds for one turn's reply outcome: the awaiting row it is written as.

    ``subject_keys`` holds the turn's candidate subjects; the row is keyed on them and on each held
    write's subject, its canonical and its aliases when it is written.
    """

    turn_id: str
    trace_id: str | None
    parent_span_id: str | None
    writes: list[OutboxItem] = field(default_factory=list[OutboxItem])
    calls: list[OutboxCall] = field(default_factory=list[OutboxCall])
    subject_keys: set[str] = field(default_factory=set[str])

    @property
    def run_id(self) -> str | None:
        """The run that held it: the first held write's ``run_id``, else the first call's."""
        for item in self.writes:
            if item.write is not None and item.write.origin.run_id is not None:
                return item.write.origin.run_id
        return next((call.run_id for call in self.calls if call.run_id is not None), None)


def outcome_program_refusal(declared: Sequence[str]) -> str | None:
    """Why a program declaring ``declared`` params cannot take a write on the reply's outcome; ``None`` when it can.

    A program declaring no params accepts any input; one declaring params is given the outcome
    under :data:`~tai42_contract.states.OUTCOME_STATUS_KEY`, so it must declare that key.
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


def _write_digest(write: StateBatchWrite) -> str:
    """A digest of what the write does: its state, subject, program and input."""
    body = {
        "state": write.state,
        "subject": write.subject.model_dump(mode="json"),
        "template_jq": write.template_jq,
        "input": write.input,
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]


def _turn_context(what: str) -> tuple[StateContext, str]:
    """The ambient conversation turn's context and id; refused off a conversation turn."""
    ctx = current_state_context()
    if ctx is None or ctx.door != "conversation" or ctx.turn_id is None:
        door = "none" if ctx is None else ctx.door
        raise OutcomeWriteRefusedError(
            f"a {what} on the reply's outcome needs a conversation turn; this run has no reply to deliver "
            f"(door: {door}{', no turn' if ctx is not None and ctx.turn_id is None else ''})"
        )
    return ctx, ctx.turn_id


class OutcomeHold:
    """The writes and calls one unit holds for its turns' reply outcomes, one set per turn."""

    def __init__(self, service: _StatesServiceBase) -> None:
        """An empty hold over ``service``'s templates and subject rules."""
        self._service = service
        self._sets: dict[str, HeldOutcomeSet] = {}
        self._holds = 0

    @property
    def sets(self) -> list[HeldOutcomeSet]:
        """The held sets in the order their turns first held."""
        return list(self._sets.values())

    def write_count(self) -> int:
        """The number of writes held across every set."""
        return sum(len(held.writes) for held in self._sets.values())

    def call_count(self) -> int:
        """The number of calls held across every set."""
        return sum(len(held.calls) for held in self._sets.values())

    def clear(self) -> None:
        """Drop everything held."""
        self._sets.clear()

    def _set_for(self, ctx: StateContext, turn_id: str) -> HeldOutcomeSet:
        held = self._sets.get(turn_id)
        if held is None:
            from tai42_skeleton.monitoring import current_trace_parent

            parent = current_trace_parent()
            held = HeldOutcomeSet(
                turn_id=turn_id,
                trace_id=parent.trace_id if parent is not None else None,
                parent_span_id=parent.parent_span_id if parent is not None else None,
            )
            self._sets[turn_id] = held
        held.subject_keys.update(subject_keys_of(ctx.candidates))
        return held

    async def hold(self, writes: list[StateBatchWrite], apply_context: ApplyContextOf) -> None:
        """Validate ``writes`` and hold them for the turn's reply outcome; all or nothing."""
        ctx, turn_id = _turn_context("write")
        stamped: list[StateBatchWrite] = []
        for write in writes:
            await self._check(write, apply_context)
            stamped.append(write if write.op_id is not None else self._keyed(turn_id, write, stamped))
        items = [
            OutboxItem(
                kind="batch",
                write=write,
                completed_origin=self._service._complete_origin(write.origin),
                batch=self._holds,
            )
            for write in stamped
        ]
        self._holds += 1
        held = self._set_for(ctx, turn_id)
        held.writes.extend(items)

    async def hold_call(self, tool: str, arguments: dict[str, Any], *, run_id: str | None) -> None:
        """Capture a call of ``tool`` with ``arguments`` and hold it for the turn's reply outcome."""
        ctx, turn_id = _turn_context("call")
        if OUTCOME_STATUS_KEY in arguments:
            raise OutcomeWriteRefusedError(
                f"a call on the reply's outcome must not carry {OUTCOME_STATUS_KEY!r}: the platform sets it "
                f"(tool {tool!r})"
            )
        payload = await deferred_call_kind("tool").capture(tool, arguments)
        self._set_for(ctx, turn_id).calls.append(OutboxCall(kind="tool", target=tool, payload=payload, run_id=run_id))

    def _keyed(self, turn_id: str, write: StateBatchWrite, pending: list[StateBatchWrite]) -> StateBatchWrite:
        """``write`` keyed ``<turn>:outcome:<digest>:<n>``; ``n`` counts the same write held before it in the unit."""
        prefix = f"{turn_id}:outcome:{_write_digest(write)}:"
        held = [item.write for s in self._sets.values() for item in s.writes if item.write is not None] + pending
        occurrence = sum(1 for w in held if w.op_id is not None and w.op_id.startswith(prefix))
        return write.model_copy(update={"op_id": f"{prefix}{occurrence}"})

    async def _check(self, write: StateBatchWrite, apply_context: ApplyContextOf) -> None:
        """Refuse a write the outcome cannot complete; check its state, subject and program."""
        if write.template_jq is None:
            raise OutcomeWriteRefusedError(
                f"a write on the reply's outcome names a template_jq program (state {write.state!r} got an ops batch)"
            )
        if not isinstance(write.input, dict):
            raise OutcomeWriteRefusedError(
                f"a write on the reply's outcome carries an object input, got {type(write.input).__name__} "
                f"(state {write.state!r}, program {write.template_jq!r})"
            )
        if OUTCOME_STATUS_KEY in write.input:
            raise OutcomeWriteRefusedError(
                f"a write on the reply's outcome must not carry {OUTCOME_STATUS_KEY!r}: the platform sets it "
                f"(state {write.state!r}, program {write.template_jq!r})"
            )
        version, subject_kinds, _entry = await apply_context(write.state)
        await self._service._validate_subject_admitted(subject_kinds, write.state, write.subject)
        template, _version, _path, _parameters, _declarations, program = await self._service._resolve_template_jq(
            write.state, version, write.template_jq, purpose="update"
        )
        declared = list(template.template_jq[program].params)
        if not declared:
            return
        refusal = outcome_program_refusal(declared)
        if refusal is not None:
            raise OutcomeWriteRefusedError(f"template_jq {program!r} on template {template.name!r} {refusal}")
        expected = set(outcome_input_params(declared))
        missing = sorted(expected - set(write.input))
        unknown = sorted(set(write.input) - expected)
        if missing or unknown:
            raise OutcomeWriteRefusedError(
                f"template_jq {program!r} on template {template.name!r} declares params {declared}; a write on the "
                f"reply's outcome carries them all but {OUTCOME_STATUS_KEY!r}, which the platform sets"
                + (f" — input missing {missing}" if missing else "")
                + (f" — {unknown} not declared" if unknown else "")
            )
