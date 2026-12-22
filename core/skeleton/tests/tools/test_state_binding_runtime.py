"""The door-layer binding runtime: merge/precedence, subject resolution, inject-before and
update-after — driven against a lightweight fake ``states`` facet (the real jq engine runs; only
the store is faked)."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateContext,
    StateInjection,
    StateSubject,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.states.errors import (
    SubjectRefusedError,
    ValueValidationError,
)
from tai42_contract.template import TemplatedText

from tai42_skeleton.tools.binding_save import validate_binding
from tai42_skeleton.tools.state_binding import apply_binding_injections, apply_binding_updates, merge_bindings

from ._fake_states_facet import WINDOW_PARAMS, FakeStates, fake_app, rows_binding, rows_states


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


def test_merge_subject_expr_door_wins_when_present_else_preset() -> None:
    # A door attach that omits subject_expr takes the preset's for the same state.
    door = StateBinding(states=[StateAttach(state="status", templates=["t1"])])
    preset = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".b"))])
    merged = merge_bindings(door, preset)
    assert merged is not None
    assert merged.states[0].subject_expr == TemplatedText(content=".b")
    both_omit = merge_bindings(door, StateBinding(states=[StateAttach(state="status")]))
    assert both_omit is not None
    assert both_omit.states[0].subject_expr is None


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
    await apply_binding_injections(fake_app(states), b, args)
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
    await apply_binding_injections(fake_app(states), b, args)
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
    await apply_binding_injections(fake_app(states), b, args)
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
        await apply_binding_injections(fake_app(states), b, {"tid": "k"})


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
        await apply_binding_injections(fake_app(states), b, {"tid": "k"})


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
    await apply_binding_injections(fake_app(states), b, args)
    # eval_template_jq was called with the resolved subject (thread/default kind + ambient scope)
    _state, subject, name, params = states.eval_calls[0]
    assert subject.kind == "thread"
    assert subject.key == "k-1"
    assert subject.target_name == "a"
    assert name == "bound"
    assert params == {}
    assert args["c"] == {"evaluated": "bound"}


async def test_an_omitted_subject_takes_the_ambient_candidate_of_the_default_kind() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"thread": "th-1"}),
        thread=None,
    )
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[StateAttach(state="status", input_injections=[StateInjection(template_jq="bound", into="c")])]
    )
    await apply_binding_injections(fake_app(states), b, {})
    _state, subject, _name, _params = states.eval_calls[0]
    assert subject == StateSubject(target_kind="agent", target_name="a", kind="thread", key="th-1")


async def test_an_omitted_subject_with_no_ambient_candidate_is_the_platforms_subject_refusal() -> None:
    ctx = StateContext(
        door="api:conversations-messages",
        candidates=SubjectCandidates(target_kind="agent", target_name="a"),
        thread=None,
    )
    states = FakeStates(record={}, ctx=ctx)
    b = StateBinding(
        states=[StateAttach(state="status", input_injections=[StateInjection(template_jq="bound", into="c")])]
    )
    with pytest.raises(SubjectRefusedError, match="resolved no subject of kind 'thread'"):
        await apply_binding_injections(fake_app(states), b, {})


async def test_validate_binding_accepts_an_omitted_subject() -> None:
    states = FakeStates(attached={"status": []})
    await validate_binding(
        fake_app(states),
        StateBinding(
            states=[
                StateAttach(state="status", input_injections=[StateInjection(jq=TemplatedText(content="."), into="x")])
            ]
        ),
        holder=None,
    )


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
    await apply_binding_injections(fake_app(states), b, {"tid": "k-2"})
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
        await apply_binding_injections(fake_app(states), b, {"tid": "k"})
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
        await apply_binding_injections(fake_app(states), b, {})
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
        await apply_binding_injections(fake_app(states), b, {})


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
    await apply_binding_injections(fake_app(states), b, args)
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
    await apply_binding_updates(fake_app(states), b, args, output, door_id="preset-x")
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
    # both updates rode ONE batch — a single transaction for the run's whole write set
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
    await apply_binding_updates(fake_app(states), b, {"tid": "k-1"}, {}, door_id="d")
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
    await apply_binding_updates(fake_app(states), b, {"tid": "k-1"}, {}, door_id="d")
    # ONE batch carries both attaches' writes — a single transaction across the run's states.
    assert len(states.enqueue_batch_calls) == 1
    assert len(states.enqueue_batch_calls[0]) == 2


async def test_two_custom_updates_read_the_record_once() -> None:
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
    await apply_binding_updates(fake_app(states), b, {"tid": "k-1"}, {"status": "done"}, door_id="d")
    # The subject's record is read ONCE for the whole attach, and the second custom update's
    # jq sees THAT snapshot (``$record`` is that one read, not a re-read).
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
        await apply_binding_updates(fake_app(states), b, {"tid": "k-1"}, {}, door_id="d")
    # The build raised before the batch was applied — nothing partial reached the store.
    assert states.enqueue_batch_calls == []


# -- template programs: params and the programs read regime ----------------------
async def test_named_injections_ride_one_batch_with_params_taken_from_the_run_input_before_the_attach() -> None:
    states = rows_states()
    b = rows_binding(
        injections=[
            StateInjection(template_jq="window", params=WINDOW_PARAMS, into="alpha"),
            StateInjection(template_jq="total", into="count"),
            StateInjection(template_jq="window", params=WINDOW_PARAMS, into="beta"),
        ]
    )
    args: dict[str, Any] = {"tid": "A-42", "alpha": 1, "beta": 3}
    await apply_binding_injections(fake_app(states), b, args)
    assert len(states.eval_batches) == 1
    # Each params jq saw the run input as it stood before the attach — the first injection's
    # value landing at ``alpha`` does not reach the third injection's params.
    assert [(name, params) for _state, _subject, name, params in states.eval_batches[0]] == [
        ("window", {"alpha": 1, "beta": 3}),
        ("total", {}),
        ("window", {"alpha": 1, "beta": 3}),
    ]
    assert args["alpha"] == {"evaluated": "window"}
    assert args["count"] == {"evaluated": "total"}
    assert args["beta"] == {"evaluated": "window"}


async def test_a_params_jq_that_yields_no_object_is_refused_at_run() -> None:
    states = rows_states()
    b = rows_binding(
        injections=[StateInjection(template_jq="window", params=TemplatedText(content=".alpha"), into="w")]
    )
    with pytest.raises(ValueValidationError, match="must yield an object"):
        await apply_binding_injections(fake_app(states), b, {"tid": "A-42", "alpha": 1})
    assert states.eval_batches == []


async def test_custom_injections_read_the_record_once_per_attach() -> None:
    states = rows_states(record={"rows": [1, 2]})
    b = rows_binding(
        injections=[
            StateInjection(jq=TemplatedText(content=".rows | length"), into="count"),
            StateInjection(jq=TemplatedText(content=".rows[0]"), into="cursor"),
        ]
    )
    args: dict[str, Any] = {"tid": "A-42"}
    await apply_binding_injections(fake_app(states), b, args)
    assert (args["count"], args["cursor"]) == (2, 1)
    assert len(states.read_calls) == 1
    assert states.eval_batches == []


async def test_named_injections_alone_read_no_record_through_the_door() -> None:
    states = rows_states(record={"rows": [1]})
    b = rows_binding(injections=[StateInjection(template_jq="rows", into="rows")])
    await apply_binding_injections(fake_app(states), b, {"tid": "A-42"})
    assert states.read_calls == []
    assert len(states.eval_batches) == 1
