"""A hook whose target is a session or an agent: each fire one input of a session, handed over, no tool run.

The input's id is the hook run's, so an attempt made again delivers the input the first delivered. Without a program
the hook's stored input is the input, else the event payload as JSON text; a program's output is the whole input and
its null delivers nothing. An agent target's session is the one the hook's subject key maps to, the hook's name where
it declares no subject. A trigger link's tool arguments reach no session; the hook's binding rides the fire.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.hooks import HookParams, HookSubject
from tai42_contract.sessions import SessionInput, SessionOrigin, SessionOriginRecord
from tai42_contract.states import StateAttach, StateBinding
from tai42_contract.template import TemplatedText

from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings

from .._fakes.hook_runs import MarkRecorder

_PAYLOAD = {"actor": "p-42", "status": "ready"}


def _hook(target_kind: str, target_name: str, **fields: object) -> HookParams:
    return HookParams.model_validate(
        {
            "owner": "k-fire",
            "name": "beacon",
            "topic": "events",
            "target_kind": target_kind,
            "target_name": target_name,
            "runs_as": "k-fire",
            "runs_as_fingerprint": "fp-fire",
            **fields,
        }
    )


async def _fired(hook_runs, hook: HookParams, payload: dict = _PAYLOAD, **on_event: Any) -> None:
    manager = InMemoryHooksManager(HooksSettings())
    hook_runs.use(manager)
    await manager.register(hook)
    await manager.on_event(hook.topic, payload, **on_event)
    await hook_runs.drain()


async def test_a_hook_at_an_agent_hands_its_input_over_and_runs_no_tool(hook_runs, make_app) -> None:
    app = make_app()
    await _fired(hook_runs, _hook("agent", "helper", input={"text": "an event came"}))

    assert app.tools.runs == []
    assert app.interactions.visit_calls == []
    ((fire, context),) = app.interactions.handed_over
    assert (fire.target_kind, fire.target_name, fire.built) == ("agent", "helper", None)
    assert fire.default_input == SessionInput(text="an event came")
    assert fire.origin == SessionOrigin(record=SessionOriginRecord(kind="hook", name="beacon"), key="beacon")
    assert context.door == "hook"
    assert fire.state_context == context


async def test_a_hook_with_no_stored_input_delivers_the_payload_as_json_text(hook_runs, make_app) -> None:
    app = make_app()
    await _fired(hook_runs, _hook("session", "s-1"))

    ((fire, _),) = app.interactions.handed_over
    assert (fire.target_kind, fire.target_name) == ("session", "s-1")
    assert fire.origin == SessionOrigin(record=SessionOriginRecord(kind="hook", name="beacon"), key="beacon")
    assert json.loads(fire.default_input.text) == _PAYLOAD


async def test_a_hook_s_start_program_builds_the_whole_input(hook_runs, make_app) -> None:
    app = make_app()
    program = TemplatedText(content='{text: ("from " + .actor)}')
    await _fired(hook_runs, _hook("session", "s-1", start_expr=program, input={"text": "unused"}))

    ((fire, _),) = app.interactions.handed_over
    assert fire.built == {"text": "from p-42"}


async def test_a_hook_s_start_program_building_null_delivers_nothing(hook_runs, make_app) -> None:
    app = make_app()
    await _fired(hook_runs, _hook("session", "s-1", start_expr=TemplatedText(content="null")))

    assert app.interactions.handed_over == []
    assert app.tools.runs == []


def _keyed_hook() -> HookParams:
    subject = HookSubject(
        target_kind="agent", target_name="helper", kind="person", key_expr=TemplatedText(content=".actor")
    )
    return _hook("agent", "helper", subject=subject)


async def test_an_agent_hook_s_two_subject_keys_give_two_sessions_keys(hook_runs, make_app) -> None:
    app = make_app()
    hook = _keyed_hook()
    await _fired(hook_runs, hook, {"actor": "p-1"})
    await _fired(hook_runs, hook, {"actor": "p-2"})

    keys = [fire.origin.key for fire, _ in app.interactions.handed_over]
    assert keys == ["p-1", "p-2"]


async def test_a_hook_s_binding_rides_its_fire_under_the_fire_s_subject_context(hook_runs, make_app) -> None:
    app = make_app()
    binding = StateBinding(states=[StateAttach(state="status")])
    hook = _keyed_hook().model_copy(update={"state_binding": binding})

    async def acted(act: object, spec: object) -> None:
        return None

    await InMemoryHooksManager._run_hook(hook, {"actor": "p-1"}, door="hook", idempotency_key="run-1", mark_acted=acted)

    ((fire, context),) = app.interactions.handed_over
    assert fire.state_binding == binding
    assert fire.binding_owner == hook.owner
    assert fire.state_context == context
    assert context.candidates is not None
    assert context.candidates.by_kind == {"person": "p-1"}


async def test_a_trigger_link_s_tool_arguments_reach_no_session(hook_runs, make_app) -> None:
    app = make_app()
    await _fired(hook_runs, _hook("session", "s-1"), tool_kwargs_override={"secret": "link"})

    ((fire, _),) = app.interactions.handed_over
    assert "link" not in fire.model_dump_json()


async def test_the_fire_s_input_id_is_the_hook_run_s_so_an_attempt_made_again_delivers_one_input(
    hook_runs, make_app
) -> None:
    app = make_app()
    hook = _hook("session", "s-1")
    for _ in range(2):
        await InMemoryHooksManager._run_hook(
            hook, _PAYLOAD, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
        )

    assert [fire.input_id for fire, _ in app.interactions.handed_over] == ["run-1", "run-1"]


async def test_a_refused_hand_over_fails_the_fire(make_app) -> None:
    app = make_app()
    app.interactions.hand_over_failure = PermissionError("session s-1 has ended")
    with pytest.raises(PermissionError, match="session s-1 has ended"):
        await InMemoryHooksManager._run_hook(
            _hook("session", "s-1"), _PAYLOAD, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
        )
