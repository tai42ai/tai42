"""A states facet stand-in patched onto the process app's facet: it records the binding runtime's writes."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
from tai42_contract.states import (
    ApplyResult,
    StateRecord,
    StateSubject,
    TemplateJqApplyResult,
    TemplateJqResult,
    UnitCommitResult,
)

from .states_set_unit import FakeSetUnit


class RecordingStatesFacet:
    """Reads answer ``record``; every write is recorded in ``applies``. With ``evaluates``, each
    template-jq evaluation is recorded in ``evals`` and answers ``{"from": <name>}``."""

    def __init__(self, record: dict[str, Any] | None = None, *, evaluates: bool = False) -> None:
        self._record = record or {}
        self._evaluates = evaluates
        self.evals: list[str] = []
        self.applies: list[tuple[str, Any]] = []
        self._recorded_sets: set[str] = set()

    def patch_onto(self, facet: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        # The facet is the process app's single, long-lived ``_states_facet`` instance, so the
        # fakes go on through monkeypatch and are lifted at teardown — a raw assignment would
        # leave them on the shared facet and answer an unrelated later test's states door.
        monkeypatch.setattr(facet, "context", self.context)
        monkeypatch.setattr(facet, "resolve_subject", self.resolve_subject)
        monkeypatch.setattr(facet, "read", self.read)
        if self._evaluates:
            monkeypatch.setattr(facet, "eval_template_jq_batch", self.eval_template_jq_batch)
        monkeypatch.setattr(facet, "apply_template_jq", self.apply_template_jq)
        monkeypatch.setattr(facet, "apply", self.apply)
        monkeypatch.setattr(facet, "enqueue_batch", self.enqueue_batch)
        monkeypatch.setattr(facet, "write_set_recorded", self.write_set_recorded)
        monkeypatch.setattr(facet, "record_write_set", self.record_write_set)
        monkeypatch.setattr(facet, "open_unit", self.open_unit)

    def context(self):
        return None

    async def resolve_subject(self, state, ref, *, principal=None) -> StateSubject:
        # The bindings here yield full subject objects, which the platform resolver validates as is.
        return StateSubject.model_validate(ref)

    async def read(self, state, subject, *, principal=None):
        return StateRecord(state=state, subject=subject, data=self._record, seq=1.0, canonical_subject=subject)

    async def eval_template_jq_batch(self, state, subject, calls) -> list[TemplateJqResult]:
        self.evals.extend(call.name for call in calls)
        return [TemplateJqResult(name=call.name, value={"from": call.name}) for call in calls]

    async def apply_template_jq(self, state, subject, name, input_, *, op_id, origin) -> TemplateJqApplyResult:
        self.applies.append((name, input_))
        return TemplateJqApplyResult(name=name, applied=True, data={}, seq=1.0, skipped=[])

    async def apply(self, state, subject, ops, *, op_id, origin) -> ApplyResult:
        self.applies.append(("__custom__", ops))
        return ApplyResult(applied=True, data={}, seq=1.0, skipped=[])

    async def write_set_recorded(self, set_key: str) -> bool:
        return set_key in self._recorded_sets

    async def record_write_set(self, set_key: str) -> None:
        self._recorded_sets.add(set_key)

    def open_unit(self) -> AbstractAsyncContextManager[FakeSetUnit]:
        return FakeSetUnit.opened(self._recorded_sets, self.enqueue_batch)

    async def enqueue_batch(self, writes, *, on_outcome=()) -> UnitCommitResult:
        # The ONE seam the door enqueues its write set through — dispatch each item to
        # ``apply`` / ``apply_template_jq`` so the recorded ``applies`` reflect the batch.
        if on_outcome:
            raise NotImplementedError("this facet holds nothing for a reply")
        results: list[ApplyResult] = []
        for item in writes:
            if item.ops is not None:
                results.append(
                    await self.apply(item.state, item.subject, item.ops, op_id=item.op_id, origin=item.origin)
                )
                continue
            outcome = await self.apply_template_jq(
                item.state, item.subject, item.template_jq, item.input, op_id=item.op_id, origin=item.origin
            )
            results.append(
                ApplyResult(applied=outcome.applied, data=outcome.data, seq=outcome.seq, skipped=outcome.skipped)
            )
        return UnitCommitResult(results=results)
