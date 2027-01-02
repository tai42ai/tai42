"""A lightweight ``states`` facet and app the door-layer binding tests drive.

The real jq engine runs; only the store is faked. The fake answers the reads the binding
runtime and the save validation make, and records every attach, detach and batch it is asked for.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from types import SimpleNamespace
from typing import Any, Literal, override

from psycopg import AsyncConnection
from tai42_contract.ownership import OwnershipAct, PrincipalId, RecordOutOfReachError
from tai42_contract.states import (
    ApplyResult,
    ResolvedTemplateJq,
    StateAttach,
    StateBatchWrite,
    StateBinding,
    StateContext,
    StateDeclaration,
    StateInjection,
    StateRecord,
    StateSubject,
    StateTemplateDocument,
    StateUpdate,
    SubjectCandidates,
    TemplateJqApplyResult,
    TemplateJqCall,
    TemplateJqReference,
    TemplateJqResult,
    UnitCommitResult,
    WriteOrigin,
)
from tai42_contract.states.errors import AttachConflictError, StateNotFoundError, ValueValidationError
from tai42_contract.states.ownership import STATE_KIND, StateOwnership
from tai42_contract.template import TemplatedText
from tai42_kit.states.template_jq import select_template_jq

from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.service.subjects import _SubjectMixin
from tai42_skeleton.states.store.declarations import DeclarationScalars
from tai42_skeleton.states.store.store import PostgresStatesStore

from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.states_set_unit import FakeSetUnit
from .._fakes.template_renderer import FakeTemplateRenderer

DECL = StateDeclaration(
    name="status", schema={"type": "object"}, subject_kinds=["thread"], default_subject_kind="thread"
)


class _ScalarStore(PostgresStatesStore):
    """The one store read the platform subject resolver makes: the declaration's scalars."""

    @override
    async def declaration_scalars(
        self, name: str, *, conn: AsyncConnection[Any] | None = None
    ) -> DeclarationScalars | None:
        if name != DECL.name:
            return None
        return DeclarationScalars(
            1, list(DECL.subject_kinds), DECL.default_subject_kind, StateOwnership(owner="user-a")
        )


class FakeStates(_SubjectMixin):
    """The subset of the ``states`` facet the binding runtime calls.

    ``resolve_subject`` is the platform's own resolver over the fake's declaration and ambient
    context; ``resolve_template_jq_batch`` answers each reference through the platform's selection
    rule over the fake's attached and declared templates.
    """

    def __init__(
        self,
        *,
        record: dict[str, Any] | None = None,
        attached: dict[str, list[str]] | None = None,
        templates: dict[str, StateTemplateDocument] | None = None,
        ctx: StateContext | None = None,
    ) -> None:
        self._record = record
        self._attached = attached or {}
        self._templates = templates or {}
        self._ctx = ctx
        self.eval_calls: list[tuple[str, StateSubject, str, dict[str, Any]]] = []
        self.eval_batches: list[list[tuple[str, StateSubject, str, dict[str, Any]]]] = []
        self.rendered_attachment_reads: list[str] = []
        self.apply_tjq_calls: list[tuple[str, StateSubject, str, Any, str | None, WriteOrigin]] = []
        self.apply_calls: list[tuple[str, StateSubject, list[dict[str, Any]], str | None, WriteOrigin]] = []
        self.enqueue_batch_calls: list[list[StateBatchWrite]] = []
        self._recorded_sets: set[str] = set()
        self.read_calls: list[tuple[str, StateSubject]] = []
        # Whom each state was asked of, in order: ``None`` is the acting principal.
        self.asked: list[tuple[str, str, PrincipalId | None]] = []
        self.usable_asks: list[list[str]] = []
        self.attached_now: list[tuple[str, str, list[str]]] = []
        self.detached_now: list[tuple[str, str]] = []
        self.resolve_tjq_batches: list[list[tuple[str, str, str, list[str]]]] = []
        self._store = _ScalarStore()

    @staticmethod
    def _ensure_available() -> None:
        return None

    async def _asked_scalars(
        self, state: str, act: OwnershipAct, *, principal: PrincipalId | None = None
    ) -> DeclarationScalars:
        """The declaration's scalars, whoever asks: the fake owns no state."""
        scalars = await self._store.declaration_scalars(state)
        if scalars is None:
            raise RecordOutOfReachError(STATE_KIND, state)
        return scalars

    async def resolve_subject(
        self, state: str, ref: str | Mapping[str, Any] | None, *, principal: PrincipalId | None = None
    ) -> StateSubject:
        self.asked.append(("resolve_subject", state, principal))
        return await super().resolve_subject(state, ref, principal=principal)

    async def assert_usable(self, states: Iterable[str]) -> None:
        self.usable_asks.append(list(states))

    async def assert_templates_usable(self, state: str, templates: Iterable[str]) -> None:
        """The fake owns no template."""

    def context(self) -> StateContext | None:
        return self._ctx

    async def resolve_template_jq_batch(
        self, refs: Sequence[TemplateJqReference]
    ) -> list[ResolvedTemplateJq | StateNotFoundError | ValueValidationError]:
        self.resolve_tjq_batches.append([(ref.state, ref.name, ref.purpose, list(ref.declared)) for ref in refs])
        results: list[ResolvedTemplateJq | StateNotFoundError | ValueValidationError] = []
        for ref in refs:
            try:
                results.append(self._resolve(ref.state, ref.name, ref.purpose, ref.declared))
            except (StateNotFoundError, ValueValidationError) as exc:
                results.append(exc)
        return results

    def _resolve(
        self, state: str, name: str, purpose: Literal["input", "update"], declared: Collection[str]
    ) -> ResolvedTemplateJq:
        attached = self._attached.get(state, [])
        names = [*attached, *(t for t in dict.fromkeys(declared) if t not in attached)]
        programs: list[tuple[str, Mapping[str, Any]]] = []
        for template in names:
            doc = self._templates.get(template)
            if doc is None and template not in attached:
                raise StateNotFoundError(f"no template {template!r}")
            programs.append((template, (doc.template_jq or {}) if doc is not None else {}))
        index, program = select_template_jq(state, name, purpose, programs)
        template = programs[index][0]
        return ResolvedTemplateJq(
            template=template,
            program=program,
            purpose=purpose,
            params=list(programs[index][1][program].params),
            path=[template],
        )

    async def get_declaration(self, state: str) -> StateDeclaration | None:
        return DECL if state == "status" else None

    async def read(
        self,
        state: str,
        subject: StateSubject,
        *,
        principal: PrincipalId | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> StateRecord | None:
        self.read_calls.append((state, subject))
        self.asked.append(("read", state, principal))
        if self._record is None:
            return None
        return StateRecord(state=state, subject=subject, data=self._record, seq=1.0, canonical_subject=subject)

    async def eval_template_jq_batch(
        self, state: str, subject: StateSubject, calls: Sequence[TemplateJqCall]
    ) -> list[TemplateJqResult]:
        self.asked.extend(("eval_template_jq_batch", state, call.principal) for call in calls)
        self.eval_batches.append([(state, subject, call.name, call.args) for call in calls])
        self.eval_calls.extend((state, subject, call.name, call.args) for call in calls)
        return [TemplateJqResult(name=call.name, value={"evaluated": call.name}) for call in calls]

    async def apply_template_jq(
        self, state, subject, name, input_, *, op_id, origin, conn=None
    ) -> TemplateJqApplyResult:
        self.apply_tjq_calls.append((state, subject, name, input_, op_id, origin))
        return TemplateJqApplyResult(name=name, applied=True, data={}, seq=1.0, skipped=[])

    async def apply(self, state, subject, ops, *, op_id, origin, conn=None) -> ApplyResult:
        self.apply_calls.append((state, subject, ops, op_id, origin))
        return ApplyResult(applied=True, data={}, seq=1.0, skipped=[])

    async def write_set_recorded(self, set_key: str) -> bool:
        return set_key in self._recorded_sets

    async def record_write_set(self, set_key: str) -> None:
        self._recorded_sets.add(set_key)

    def open_unit(self) -> AbstractAsyncContextManager[FakeSetUnit]:
        return FakeSetUnit.opened(self._recorded_sets, self.enqueue_batch)

    async def enqueue_batch(
        self, writes: list[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()
    ) -> UnitCommitResult:
        # Stand in for the pending save: record the batch, then dispatch each item (STABLY sorted by
        # ``(state, subject)``) to ``apply`` / ``apply_template_jq``, returning results in input
        # order — so the per-call assertions and the batch-shape assertions both hold.
        if on_outcome:
            raise NotImplementedError("this facet holds nothing for a reply")
        self.enqueue_batch_calls.append(list(writes))
        self.asked.extend(("write", write.state, write.principal) for write in writes)
        order = sorted(
            range(len(writes)),
            key=lambda i: (
                writes[i].state,
                writes[i].subject.target_kind,
                writes[i].subject.target_name,
                writes[i].subject.kind,
                writes[i].subject.key,
            ),
        )
        results: dict[int, ApplyResult] = {}
        for i in order:
            item = writes[i]
            if item.ops is not None:
                results[i] = await self.apply(item.state, item.subject, item.ops, op_id=item.op_id, origin=item.origin)
                continue
            assert item.template_jq is not None
            outcome = await self.apply_template_jq(
                item.state, item.subject, item.template_jq, item.input, op_id=item.op_id, origin=item.origin
            )
            results[i] = ApplyResult(
                applied=outcome.applied, data=outcome.data, seq=outcome.seq, skipped=outcome.skipped
            )
        return UnitCommitResult(results=[results[i] for i in range(len(writes))])

    async def list_attachments(self, state: str, *, template: str | None = None):
        names = self._attached.get(state, [])
        rows = [{"state": state, "template": t} for t in names]
        if template is not None:
            return [r for r in rows if r["template"] == template]
        return rows

    async def attach(self, state: str, template: str, body) -> None:
        if template in self._attached.get(state, []):
            raise AttachConflictError(f"{template} already attached on {state}")
        self.attached_now.append((state, template, list(body.path)))
        self._attached.setdefault(state, []).append(template)

    async def check_attach(self, state: str, template: str, body) -> None:
        if template in self._attached.get(state, []):
            raise AttachConflictError(f"{template} already attached on {state}")
        if template not in self._templates:
            raise StateNotFoundError(f"template {template!r} does not exist")

    async def take_back_attachment(self, state: str, template: str) -> None:
        self.detached_now.append((state, template))
        self._attached[state].remove(template)

    def attachments_lock(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def get_template(self, name: str) -> StateTemplateDocument | None:
        return self._templates.get(name)

    def _rendered_named(self, name: str) -> SimpleNamespace:
        doc = self._templates.get(name)
        return SimpleNamespace(name=name, reads=doc.reads if doc is not None else "free")

    async def rendered_attachments(self, state: str) -> list[SimpleNamespace]:
        self.rendered_attachment_reads.append(state)
        return [SimpleNamespace(template=self._rendered_named(t)) for t in self._attached.get(state, [])]

    async def get_rendered_template(self, name: str) -> SimpleNamespace | None:
        return self._rendered_named(name) if name in self._templates else None


# The stored files the by-id slots of the binding tests name; the stored-id check asks their records.
BY_ID_PROVIDER = InMemoryBytesStorage(dict.fromkeys(("subj", "scope", "inj", "upd", "op", "broken-expr"), b"."))


def fake_storage(resource_manager: Any) -> SimpleNamespace:
    """The app's storage facet: ``resource_manager``, and the provider holding the ids the by-id slots name."""
    return SimpleNamespace(resource_manager=resource_manager, provider=BY_ID_PROVIDER)


def fake_app(states: FakeStates | StatesService, resources: dict[str, str] | None = None) -> Any:
    storage = fake_storage(FakeTemplateRenderer(resources or {}))
    return SimpleNamespace(states=states, storage=storage, on_serving_loop=lambda: False)


# -- template programs: the rows-view template, its states and its bindings --
def rows_template(reads: str = "free") -> StateTemplateDocument:
    """A template with three input programs, one taking two params, and one update program."""
    return StateTemplateDocument.model_validate(
        {
            "name": "rows-view",
            "reads": reads,
            "schema": {"type": "object"},
            "template_jq": {
                "rows": {"purpose": "input", "jq": {"content": ".rows"}},
                "window": {"purpose": "input", "params": ["alpha", "beta"], "jq": {"content": ".rows"}},
                "total": {"purpose": "input", "jq": {"content": ".rows | length"}},
                "put": {"purpose": "update", "writes": [["rows"]], "jq": {"content": "[]"}},
            },
        }
    )


def rows_states(*, reads: str = "free", attached: bool = True, record: dict[str, Any] | None = None) -> FakeStates:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    return FakeStates(
        record=record,
        attached={"status": ["rows-view"]} if attached else {},
        templates={"rows-view": rows_template(reads)},
        ctx=ctx,
    )


def rows_binding(
    *,
    injections: Sequence[StateInjection] = (),
    updates: Sequence[StateUpdate] = (),
    templates: Sequence[str] = (),
) -> StateBinding:
    return StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                templates=list(templates),
                input_injections=list(injections),
                updates=list(updates),
            )
        ]
    )


WINDOW_PARAMS = TemplatedText(content="{alpha: .alpha, beta: .beta}")
