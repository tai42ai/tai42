"""The door-layer binding runtime: merge/precedence, subject resolution, inject-before,
update-after, and the save-time validate-and-attach seam — driven against a lightweight fake
``states`` facet (the real jq engine runs; only the store is faked)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from types import SimpleNamespace
from typing import Any, Literal

import pytest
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
    TemplateJqReference,
    TemplateJqResult,
    UnitCommitResult,
    WriteOrigin,
)
from tai42_contract.states.errors import (
    AttachConflictError,
    StateNotFoundError,
    SubjectRefusedError,
    ValueValidationError,
)
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_kit.states.template_jq import select_template_jq
from tai42_kit.utils.data import JqCompileError

from tai42_skeleton.states.service.subjects import _SubjectMixin
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager
from tai42_skeleton.tools.state_binding import (
    apply_binding_injections,
    apply_binding_updates,
    merge_bindings,
    validate_and_attach_binding,
    validate_binding,
    validate_restored_binding,
)

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.recording_storage import RecordingStorage
from .._fakes.stored_file_ownership import HeldStoredFiles, install_stored_file_ownership
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_by
from ..template.test_resource_manager import _InMemoryStorage

_DECL = StateDeclaration(
    name="status", schema={"type": "object"}, subject_kinds=["thread"], default_subject_kind="thread"
)


class _ScalarStore:
    """The one store read the platform subject resolver makes: the declaration's scalars."""

    async def declaration_scalars(self, name: str) -> tuple[int, list[str], str] | None:
        if name != _DECL.name:
            return None
        return 1, list(_DECL.subject_kinds), _DECL.default_subject_kind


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
        self.apply_tjq_calls: list[tuple[str, StateSubject, str, Any, str | None, WriteOrigin]] = []
        self.apply_calls: list[tuple[str, StateSubject, list[dict[str, Any]], str | None, WriteOrigin]] = []
        self.enqueue_batch_calls: list[list[StateBatchWrite]] = []
        self.read_calls: list[tuple[str, StateSubject]] = []
        self.attached_now: list[tuple[str, str, list[str]]] = []
        self.resolve_tjq_batches: list[list[tuple[str, str, str, list[str]]]] = []
        self._store = _ScalarStore()  # type: ignore[assignment]

    @staticmethod
    def _ensure_available() -> None:
        return None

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
        return _DECL if state == "status" else None

    async def read(self, state: str, subject: StateSubject) -> StateRecord | None:
        self.read_calls.append((state, subject))
        if self._record is None:
            return None
        return StateRecord(state=state, subject=subject, data=self._record, seq=1.0, canonical_subject=subject)

    async def eval_template_jq(
        self, state: str, subject: StateSubject, name: str, params: dict[str, Any]
    ) -> TemplateJqResult:
        self.eval_calls.append((state, subject, name, params))
        return TemplateJqResult(name=name, value={"evaluated": name})

    async def apply_template_jq(self, state, subject, name, input_, *, op_id, origin) -> TemplateJqApplyResult:
        self.apply_tjq_calls.append((state, subject, name, input_, op_id, origin))
        return TemplateJqApplyResult(name=name, applied=True, data={}, seq=1.0, skipped=[])

    async def apply(self, state, subject, ops, *, op_id, origin) -> ApplyResult:
        self.apply_calls.append((state, subject, ops, op_id, origin))
        return ApplyResult(applied=True, data={}, seq=1.0, skipped=[])

    async def enqueue_batch(self, writes: list[StateBatchWrite]) -> UnitCommitResult:
        # Stand in for the pending save: record the batch, then dispatch each item (STABLY sorted by
        # ``(state, subject)``) to ``apply`` / ``apply_template_jq``, returning results in input
        # order — so the per-call assertions and the batch-shape assertions both hold.
        self.enqueue_batch_calls.append(list(writes))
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

    async def get_template(self, name: str) -> StateTemplateDocument | None:
        return self._templates.get(name)


class FakeResourceManager:
    """The subset of the resource manager the binding render seam calls. Renders a slot's
    templated text to its jq program: an inline ``content`` is its own text; a stored ``id``
    is looked up in ``resources`` and a MISSING id raises the manager's not-found refusal, so
    the door's by-id save check fails just as it would against a real store."""

    def __init__(self, resources: dict[str, str] | None = None) -> None:
        self._resources = resources or {}

    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        if text.id is not None:
            if text.id not in self._resources:
                raise TemplateNotFoundError(
                    f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
                )
            return self._resources[text.id]
        assert text.content is not None
        return text.content


# The stored files the by-id slots below name; the stored-id check asks their records.
_BY_ID_PROVIDER = RecordingStorage(dict.fromkeys(("subj", "scope", "inj", "upd", "op", "broken-expr"), (b".", None)))


@pytest.fixture(autouse=True)
def _by_id_stored_files(monkeypatch: pytest.MonkeyPatch) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    install_stored_file_ownership(monkeypatch, HeldStoredFiles(_BY_ID_PROVIDER))


def _storage(resource_manager: Any) -> SimpleNamespace:
    """The app's storage facet: ``resource_manager``, and the provider holding the ids the by-id slots below name."""
    return SimpleNamespace(resource_manager=resource_manager, provider=_BY_ID_PROVIDER)


def _app(states: FakeStates, resources: dict[str, str] | None = None) -> Any:
    return SimpleNamespace(states=states, storage=_storage(FakeResourceManager(resources)))


# -- merge / precedence -------------------------------------------------------
def test_merge_door_wins_subject_unions_templates_concats_and_appends_preset_only() -> None:
    door = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".a"),
                templates=["t1"],
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="d")],
            )
        ]
    )
    preset = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".b"),
                templates=["t2"],
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="p")],
            ),
            StateAttach(state="events", subject_expr=TemplatedText(content=".c")),
        ]
    )
    merged = merge_bindings(door, preset)
    assert merged is not None
    assert [a.state for a in merged.states] == ["status", "events"]
    status = merged.states[0]
    assert status.subject_expr == TemplatedText(content=".a")  # door wins
    assert status.templates == ["t1", "t2"]  # union, door-first
    assert [i.into for i in status.input_injections] == ["d", "p"]  # concat door-first
    assert merge_bindings(None, preset) is preset
    assert merge_bindings(door, None) is door


def test_merge_scope_expr_door_wins_when_present_else_preset() -> None:
    # The door's scope_expr wins WHEN PRESENT; when the door names none, the preset's is used.
    door_with = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".a"), scope_expr=TemplatedText(content=".d")
            )
        ]
    )
    door_without = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".a"))])
    preset = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".b"), scope_expr=TemplatedText(content=".p")
            )
        ]
    )
    won = merge_bindings(door_with, preset)
    assert won is not None
    assert won.states[0].scope_expr == TemplatedText(content=".d")  # door's wins when present
    fell_back = merge_bindings(door_without, preset)
    assert fell_back is not None
    assert fell_back.states[0].scope_expr == TemplatedText(content=".p")  # preset's used when door names none


# -- subject resolution -------------------------------------------------------
async def test_subject_from_full_object_expression() -> None:
    states = FakeStates(record={"seen": True})
    # subject_expr yields a FULL subject object → used directly, no ambient scope needed.
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(
                    content='{target_kind: "agent", target_name: "a", kind: "thread", key: .id}'
                ),
                input_injections=[StateInjection(jq=TemplatedText(content=".seen"), into="out")],
            )
        ]
    )
    args = {"id": "t-1"}
    await apply_binding_injections(_app(states), b, args)
    assert args["out"] is True


async def test_scope_expr_false_skips_the_state_for_the_run() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={"n": 5}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                scope_expr=TemplatedText(content=".enabled"),  # a boolean predicate over the run input
                input_injections=[StateInjection(jq=TemplatedText(content=".n"), into="n")],
            )
        ]
    )
    args = {"tid": "t-9", "enabled": False}
    await apply_binding_injections(_app(states), b, args)
    assert "n" not in args  # the false predicate skipped the whole state
    assert states.eval_calls == []


async def test_scope_expr_true_engages_the_state() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={"n": 5}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                scope_expr=TemplatedText(content=".enabled"),
                input_injections=[StateInjection(jq=TemplatedText(content=".n"), into="n")],
            )
        ]
    )
    args = {"tid": "t-9", "enabled": True}
    await apply_binding_injections(_app(states), b, args)
    assert args["n"] == 5


async def test_scope_expr_non_boolean_is_loud() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                scope_expr=TemplatedText(content='"nope"'),
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="x")],
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="must yield a boolean"):
        await apply_binding_injections(_app(states), b, {"tid": "k"})


async def test_subject_key_with_no_scope_and_no_ambient_context_is_loud() -> None:
    states = FakeStates(ctx=None)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="x")],
            )
        ]
    )
    with pytest.raises(SubjectRefusedError, match="names no target and no ambient context"):
        await apply_binding_injections(_app(states), b, {"tid": "k"})


async def test_subject_uses_ambient_context_scope_and_default_kind() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                input_injections=[StateInjection(template_jq="bound", into="c")],
            )
        ]
    )
    args = {"tid": "k-1"}
    await apply_binding_injections(_app(states), b, args)
    # eval_template_jq was called with the resolved subject (thread/default kind + ambient scope)
    _state, subject, name, params = states.eval_calls[0]
    assert subject.kind == "thread"
    assert subject.key == "k-1"
    assert subject.target_name == "a"
    assert name == "bound"
    assert params == {}
    assert args["c"] == {"evaluated": "bound"}


async def test_subject_kind_key_object_takes_the_ambient_target() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content='{kind: "thread", key: .tid}'),
                input_injections=[StateInjection(template_jq="bound", into="c")],
            )
        ]
    )
    await apply_binding_injections(_app(states), b, {"tid": "k-2"})
    _state, subject, _name, _params = states.eval_calls[0]
    assert subject == StateSubject(target_kind="agent", target_name="a", kind="thread", key="k-2")


async def test_subject_expr_yielding_null_is_refused_by_the_binding() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".missing"),
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="x")],
            )
        ]
    )
    with pytest.raises(ValueValidationError) as excinfo:
        await apply_binding_injections(_app(states), b, {"tid": "k"})
    assert str(excinfo.value) == (
        "state binding subject_expr for state 'status' must yield a non-empty key string or a full subject "
        "object, got None"
    )


@pytest.mark.parametrize(
    ("expr", "message"),
    [
        ('"  "', "state 'status': a subject key must be a non-empty string, got '  '"),
        ("7", "state 'status': a subject is a subject object, a key string or omitted, got 7"),
        (
            '{target_kind: "agent", kind: "thread", key: "k"}',
            "state 'status': an explicit subject must give both target_kind and target_name or neither",
        ),
    ],
)
async def test_an_unresolvable_subject_is_the_platforms_subject_refusal(expr: str, message: str) -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=expr),
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="x")],
            )
        ]
    )
    with pytest.raises(SubjectRefusedError) as excinfo:
        await apply_binding_injections(_app(states), b, {})
    assert str(excinfo.value) == message


async def test_a_malformed_full_subject_object_is_a_subject_refusal() -> None:
    states = FakeStates(record={})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content='{target_kind: "agent", target_name: "a", kind: "thread"}'),
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="x")],
            )
        ]
    )
    with pytest.raises(SubjectRefusedError, match="is not a valid subject: key: "):
        await apply_binding_injections(_app(states), b, {})


# -- injections ---------------------------------------------------------------
async def test_named_injection_calls_eval_and_custom_runs_jq_over_record_and_input() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={"count": 3}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                input_injections=[
                    StateInjection(template_jq="view", into="v"),
                    StateInjection(jq=TemplatedText(content="{c: .count, given: $input.tid}"), into="w"),
                ],
            )
        ]
    )
    args = {"tid": "k"}
    await apply_binding_injections(_app(states), b, args)
    assert args["v"] == {"evaluated": "view"}
    assert args["w"] == {"c": 3, "given": "k"}


# -- updates ------------------------------------------------------------------
async def test_named_update_adapts_input_and_custom_update_authors_ops() -> None:
    ctx = StateContext(door="schedule", candidates=SubjectCandidates(target_kind="agent", target_name="a"), thread=None)
    states = FakeStates(record={"last": None}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                updates=[
                    StateUpdate(
                        template_jq="mark",
                        adapter=TemplatedText(content="{verdict: .status}"),
                        op_id=TemplatedText(content="$input.tid"),
                    ),
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .}]')),
                ],
            )
        ]
    )
    args = {"tid": "k-7"}
    output = {"status": "done"}
    await apply_binding_updates(_app(states), b, args, output, door_id="preset-x")
    # named update: adapter shaped the input, op_id resolved, template-independent consumer label
    _s, _subj, name, adapted, op_id, origin = states.apply_tjq_calls[0]
    assert name == "mark"
    assert adapted == {"verdict": "done"}
    assert op_id == "k-7"
    assert origin.consumer == "template_jq"
    assert origin.meta == {"template_jq": "mark"}
    # custom update: authored the batch, door-scoped writer
    _s2, _subj2, ops, _op2, origin2 = states.apply_calls[0]
    assert ops == [{"op": "set", "path": ["last"], "value": {"status": "done"}}]
    assert origin2.consumer == "door:preset-x"
    # both updates rode ONE batch — a single transaction for the node's whole write set
    assert len(states.enqueue_batch_calls) == 1
    assert len(states.enqueue_batch_calls[0]) == 2


async def test_two_updates_on_one_state_ride_one_batch() -> None:
    ctx = StateContext(door="schedule", candidates=SubjectCandidates(target_kind="agent", target_name="a"), thread=None)
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                updates=[
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["a"], value: 1}]')),
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["b"], value: 2}]')),
                ],
            )
        ]
    )
    await apply_binding_updates(_app(states), b, {"tid": "k-1"}, {}, door_id="d")
    assert len(states.enqueue_batch_calls) == 1
    batch = states.enqueue_batch_calls[0]
    assert [item.state for item in batch] == ["status", "status"]
    assert [item.ops for item in batch] == [
        [{"op": "set", "path": ["a"], "value": 1}],
        [{"op": "set", "path": ["b"], "value": 2}],
    ]


async def test_binding_spanning_two_states_lands_one_atomic_batch() -> None:
    ctx = StateContext(door="schedule", candidates=SubjectCandidates(target_kind="agent", target_name="a"), thread=None)
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["a"], value: 1}]'))],
            ),
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content='.tid + "-2"'),
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["b"], value: 2}]'))],
            ),
        ]
    )
    await apply_binding_updates(_app(states), b, {"tid": "k-1"}, {}, door_id="d")
    # ONE batch carries both attaches' writes — a single transaction across the node's states.
    assert len(states.enqueue_batch_calls) == 1
    assert len(states.enqueue_batch_calls[0]) == 2


async def test_two_custom_updates_read_the_node_entry_record_once() -> None:
    ctx = StateContext(door="schedule", candidates=SubjectCandidates(target_kind="agent", target_name="a"), thread=None)
    states = FakeStates(record={"seen": "original"}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                updates=[
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .}]')),
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["echo"], value: $record.seen}]')),
                ],
            )
        ]
    )
    await apply_binding_updates(_app(states), b, {"tid": "k-1"}, {"status": "done"}, door_id="d")
    # The node-entry record is read ONCE for the whole attach, and the second custom update's
    # jq sees THAT snapshot (``$record`` is the node-entry record, not a re-read).
    assert states.read_calls == [("status", states.enqueue_batch_calls[0][0].subject)]
    second_ops = states.enqueue_batch_calls[0][1].ops
    assert second_ops == [{"op": "set", "path": ["echo"], "value": "original"}]


async def test_a_build_time_update_failure_applies_no_batch() -> None:
    ctx = StateContext(door="schedule", candidates=SubjectCandidates(target_kind="agent", target_name="a"), thread=None)
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".tid"),
                updates=[
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["a"], value: 1}]')),
                    StateUpdate(jq=TemplatedText(content='"not a list"')),
                ],
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="must return an op batch"):
        await apply_binding_updates(_app(states), b, {"tid": "k-1"}, {}, door_id="d")
    # The build raised before the batch was applied — nothing partial reached the store.
    assert states.enqueue_batch_calls == []


# -- attach-on-use / validate at save -----------------------------------------
async def test_attach_on_use_attaches_absent_and_skips_present_idempotently() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"v": {"purpose": "input", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    # 'planner' already attached → skipped; 'other' absent → attached once.
    tpl2 = StateTemplateDocument.model_validate({"name": "other", "schema": {"type": "object"}, "template_jq": {}})
    states._templates["other"] = tpl2
    b = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), templates=["planner", "other"])]
    )
    await validate_and_attach_binding(_app(states), b)
    assert states.attached_now == [("status", "other", ["other"])]


async def test_attach_failure_or_occupied_path_fails_the_save() -> None:
    # attach raising (an occupied path / conflict) propagates loudly.
    class BoomStates(FakeStates):
        async def attach(self, state, template, body):
            raise AttachConflictError("occupied")

    b = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), templates=["dup"])])
    with pytest.raises(AttachConflictError):
        await validate_and_attach_binding(_app(BoomStates(attached={"status": []})), b)


async def test_named_update_without_adapter_but_declared_params_is_refused_at_save() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"put": {"purpose": "update", "params": ["id"], "writes": [], "jq": {"content": "[]"}}},
        }
    )
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".id"), updates=[StateUpdate(template_jq="put")]
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="no adapter"):
        await validate_and_attach_binding(_app(states), b)


async def test_validate_binding_resolves_a_declared_template_without_attaching() -> None:
    # The dry-run (validate) seam performs NO attach: a named program in a template the
    # binding declares to attach resolves against the declared set, and nothing is attached.
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"v": {"purpose": "input", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": []}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                templates=["planner"],
                input_injections=[StateInjection(template_jq="v", into="x")],
            )
        ]
    )
    await validate_binding(_app(states), b)
    assert states.attached_now == []  # dry run attaches nothing


async def test_save_resolves_every_named_program_in_one_call_with_its_purpose_and_the_bindings_templates() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {
                "v": {"purpose": "input", "jq": {"content": "."}},
                "put": {"purpose": "update", "params": ["id"], "writes": [], "jq": {"content": "[]"}},
            },
        }
    )
    states = FakeStates(attached={"status": []}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                templates=["planner"],
                input_injections=[StateInjection(template_jq="v", into="x")],
                updates=[StateUpdate(template_jq="planner.put", adapter=TemplatedText(content="{id: .}"))],
            )
        ]
    )
    await validate_binding(_app(states), b)
    assert states.resolve_tjq_batches == [
        [("status", "v", "input", ["planner"]), ("status", "planner.put", "update", ["planner"])]
    ]


async def test_save_refuses_an_unqualified_name_another_attached_template_also_declares() -> None:
    # ``mark`` is unique among the binding's own templates, but ``other`` — attached on the state —
    # declares it too: the run-time resolver would refuse it, so the save refuses it.
    def _tpl(name: str) -> StateTemplateDocument:
        return StateTemplateDocument.model_validate(
            {
                "name": name,
                "schema": {"type": "object"},
                "template_jq": {"mark": {"purpose": "input", "jq": {"content": "."}}},
            }
        )

    states = FakeStates(attached={"status": ["other"]}, templates={"planner": _tpl("planner"), "other": _tpl("other")})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                templates=["planner"],
                input_injections=[StateInjection(template_jq="mark", into="x")],
            )
        ]
    )
    with pytest.raises(ValueValidationError, match=r"\(other, planner\); qualify it as <template>\.mark"):
        await validate_binding(_app(states), b)


async def test_validate_binding_compiles_scope_custom_and_qualified_named_exprs() -> None:
    # One binding exercising every validate branch WITHOUT attaching: scope_expr, a custom-jq
    # injection, a custom-jq update with an op_id, and a qualified named update carrying an
    # adapter — the named one resolved against a declared (un-attached) template while an
    # unrelated attached template is skipped.
    planner = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"mark": {"purpose": "update", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["other"]}, templates={"planner": planner})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                scope_expr=TemplatedText(content=".ok"),
                templates=["planner"],
                input_injections=[StateInjection(jq=TemplatedText(content="{v: .}"), into="x")],
                updates=[
                    StateUpdate(jq=TemplatedText(content="[]"), op_id=TemplatedText(content=".id")),
                    StateUpdate(template_jq="planner.mark", adapter=TemplatedText(content="{v: 1}")),
                ],
            )
        ]
    )
    await validate_binding(_app(states), b)
    assert states.attached_now == []


async def test_validate_binding_qualified_unknown_template_is_refused() -> None:
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                updates=[StateUpdate(template_jq="ghost.mark")],
            )
        ]
    )
    with pytest.raises(StateNotFoundError, match="not attached"):
        await validate_binding(_app(states), b)


async def test_validate_binding_ambiguous_program_is_refused() -> None:
    tpl_a = StateTemplateDocument.model_validate(
        {
            "name": "a",
            "schema": {"type": "object"},
            "template_jq": {"mark": {"purpose": "update", "jq": {"content": "."}}},
        }
    )
    tpl_b = StateTemplateDocument.model_validate(
        {
            "name": "b",
            "schema": {"type": "object"},
            "template_jq": {"mark": {"purpose": "update", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["a", "b"]}, templates={"a": tpl_a, "b": tpl_b})
    b = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".id"), updates=[StateUpdate(template_jq="mark")]
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="more than one"):
        await validate_binding(_app(states), b)


async def test_validate_binding_purpose_mismatch_is_refused() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"vin": {"purpose": "input", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".id"), updates=[StateUpdate(template_jq="vin")]
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="has purpose"):
        await validate_binding(_app(states), b)


async def test_validate_binding_missing_declared_template_is_a_loud_refusal() -> None:
    # A declared template that does not exist cannot be attached — the dry run refuses it,
    # the SAME rejection the save seam's attach would raise, without attaching.
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), templates=["ghost"])]
    )
    with pytest.raises(StateNotFoundError, match="does not exist"):
        await validate_binding(_app(states), b)
    assert states.attached_now == []


async def test_named_injection_referencing_unknown_program_is_refused_at_save() -> None:
    tpl = StateTemplateDocument.model_validate({"name": "planner", "schema": {"type": "object"}, "template_jq": {}})
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                input_injections=[StateInjection(template_jq="ghost", into="x")],
            )
        ]
    )
    with pytest.raises(StateNotFoundError):
        await validate_and_attach_binding(_app(states), b)


async def test_save_resolves_one_batch_per_attached_state_and_none_for_a_state_without_named_programs() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {
                "v": {"purpose": "input", "jq": {"content": "."}},
                "put": {"purpose": "update", "params": [], "writes": [], "jq": {"content": "[]"}},
            },
        }
    )
    states = FakeStates(attached={"status": ["planner"], "events": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                input_injections=[StateInjection(template_jq="v", into="x")],
                updates=[StateUpdate(template_jq="put")],
            ),
            StateAttach(
                state="relay",
                subject_expr=TemplatedText(content=".id"),
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="y")],
            ),
            StateAttach(
                state="events",
                subject_expr=TemplatedText(content=".id"),
                updates=[StateUpdate(template_jq="planner.put")],
            ),
        ]
    )
    await validate_and_attach_binding(_app(states), b)
    assert states.resolve_tjq_batches == [
        [("status", "v", "input", []), ("status", "put", "update", [])],
        [("events", "planner.put", "update", [])],
    ]


@pytest.mark.parametrize(
    ("injections", "expected"),
    [
        # The refused named reference comes first: its refusal is the save's.
        (
            [StateInjection(template_jq="ghost", into="x"), StateInjection(jq=TemplatedText(content="(("), into="y")],
            StateNotFoundError,
        ),
        # A bad custom jq comes first: its compile error is the save's, not the later slot's refusal.
        (
            [StateInjection(jq=TemplatedText(content="(("), into="y"), StateInjection(template_jq="ghost", into="x")],
            JqCompileError,
        ),
    ],
)
async def test_save_refuses_at_the_first_failing_slot_in_slot_order(
    injections: list[StateInjection], expected: type[Exception]
) -> None:
    tpl = StateTemplateDocument.model_validate({"name": "planner", "schema": {"type": "object"}, "template_jq": {}})
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), input_injections=injections)]
    )
    with pytest.raises(expected) as excinfo:
        await validate_and_attach_binding(_app(states), b)
    assert type(excinfo.value) is expected
    assert len(states.resolve_tjq_batches) == 1


# -- by-id slots: render-then-compile at save --------------------------------
@pytest.mark.parametrize("check", [validate_and_attach_binding, validate_binding])
async def test_a_slot_naming_an_id_the_store_lacks_is_refused_before_any_render(check: Any) -> None:
    # The stored-id check runs first and reads every slot, so a missing id is refused with
    # its site even where the render would answer something else.
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(id="jq/subject"),
                updates=[StateUpdate(jq=TemplatedText(content="[]"), op_id=TemplatedText(id="jq/op"))],
            )
        ]
    )
    with pytest.raises(ValueValidationError) as caught:
        await check(_app(states, resources={"jq/subject": ".id", "jq/op": ".id"}), b)
    assert str(caught.value) == (
        "stored id 'jq/subject' at states[0].subject_expr is not a stored template\n"
        "stored id 'jq/op' at states[0].updates[0].op_id is not a stored template"
    )
    assert states.attached_now == []


async def test_by_id_slots_resolve_and_compile_at_save() -> None:
    # By-id slots across every jq position resolve to their programs, which then compile with
    # the binding's prelude; the save accepts them and attaches nothing beyond the declared use.
    states = FakeStates(attached={"status": []}, templates={})
    resources = {
        "subj": ".id",
        "scope": ".ok",
        "inj": "{v: .}",
        "upd": "[]",
        "op": ".id",
    }
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(id="subj"),
                scope_expr=TemplatedText(id="scope"),
                input_injections=[StateInjection(jq=TemplatedText(id="inj"), into="x")],
                updates=[StateUpdate(jq=TemplatedText(id="upd"), op_id=TemplatedText(id="op"))],
            )
        ]
    )
    await validate_and_attach_binding(_app(states, resources=resources), b)
    assert states.attached_now == []


def _real_resource_manager(resources: dict[str, str]) -> ResourceManager:
    """A real resource manager over an in-memory store holding ``resources``."""

    class _Store(_InMemoryStorage):
        def __init__(self) -> None:
            super().__init__(resources)

    registry = StorageRegistry()
    registry.register_storage(_Store)
    return ResourceManager(
        registry.provider, on_evicted=lambda _eviction: None, held_by=app_held_by, stored_uses=EveryStoredIdUsable
    )


async def test_by_id_slot_whose_stored_body_cannot_be_rendered_fails_the_save_loudly() -> None:
    # A stored slot body with broken Jinja fails its render at save: a LOUD refusal naming the
    # slot and the id, never an unmapped template-engine error.
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(id="broken-expr"))])
    app: Any = SimpleNamespace(states=states, storage=_storage(_real_resource_manager({"broken-expr": "{{ oops"})))
    with pytest.raises(
        ValueValidationError,
        match=r"state binding subject_expr for state 'status' references stored id 'broken-expr', "
        r"which could not be rendered",
    ):
        await validate_and_attach_binding(app, b)


async def test_inline_slot_that_cannot_be_rendered_fails_the_save_loudly() -> None:
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content='"{{ oops"'))])
    app: Any = SimpleNamespace(states=states, storage=_storage(_real_resource_manager({})))
    with pytest.raises(
        ValueValidationError,
        match=r"state binding subject_expr for state 'status' is not a renderable template",
    ):
        await validate_and_attach_binding(app, b)


# -- a restore asks the records only -----------------------------------------------------------


class _NoRender:
    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        raise AssertionError(f"rendered {text!r}")


def _private_slot_binding(subject: str = "x/subj") -> StateBinding:
    return StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(id=subject),
                updates=[StateUpdate(jq=TemplatedText(content='{% include "x/upd" %}'))],
            )
        ]
    )


async def test_a_restored_binding_naming_another_maker_s_private_files_renders_none_and_attaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .._fakes.caller_identity import bound_caller_identity
    from .._fakes.stored_file_ownership import stage_another_makers_private_file

    stage_another_makers_private_file(monkeypatch, "x/subj")
    from tai42_skeleton.storage import ownership as ownership_module

    ownership_module._STORE.own("x/upd", "x")  # type: ignore[attr-defined]
    states = FakeStates(attached={"status": []}, templates={})
    app: Any = SimpleNamespace(states=states, storage=SimpleNamespace(resource_manager=_NoRender(), provider=None))

    with bound_caller_identity("root", is_admin=True):
        with pytest.raises(ValueValidationError, match=r"stored id 'x/subj' at states\[0\]\.subject_expr is not"):
            await validate_and_attach_binding(app, _private_slot_binding())
        await validate_restored_binding(app, _private_slot_binding())

    absent = _private_slot_binding("x/absent")
    with bound_caller_identity("root", is_admin=True), pytest.raises(ValueValidationError, match="'x/absent'"):
        await validate_restored_binding(app, absent)
