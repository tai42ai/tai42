"""A state binding's update set applied again under its run's scope evaluates nothing.

Driven through the doors that apply one at least once (a bare end's delivery, a session input's turn)
over the real store on the in-memory Postgres.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import DeferredBinding, current_deferred_binding
from tai42_contract.states import (
    AttachBody,
    StateBinding,
    StateContext,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.template import TemplatedText
from tai42_contract.tools import DeliveryAddress

from tai42_skeleton.interactions.delivery_ladder import deliver_run_outcome
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.tools import state_binding
from tai42_skeleton.tools.door_run import door_run
from tai42_skeleton.tools.state_binding import apply_binding_updates, run_attaches

from .._fakes.settled_attaches import settled
from .._fakes.template_renderer import FakeTemplateRenderer
from ._update_sets import (
    CLOSE_PROGRAM,
    RECORD_SCHEMA,
    close_then_reopen,
    closing,
    updates_of,
)
from .conftest import FakeStatesPg
from .fake_service_store import binding_app

pytestmark = pytest.mark.usefixtures("door_context")

_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_TEMPLATE = StateTemplateDocument.model_validate(
    {
        "name": "closer",
        "schema": RECORD_SCHEMA,
        "template_jq": {
            "close": {
                "purpose": "update",
                "writes": [["closed"]],
                "jq": {
                    "content": 'if .closed then error("closed already") '
                    'else [{op: "set", path: ["closed"], value: true}] end'
                },
            },
        },
    }
)
_CLOSING_TEMPLATE = updates_of("notes", StateUpdate(template_jq="close"))


@pytest.fixture
async def notes(pg_svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> StatesService:
    """The service with ``notes`` declared, served as the process app's states."""
    await pg_svc.put_declaration(
        StateDeclaration(
            name="notes", schema={"type": "object"}, subject_kinds=["thread"], default_subject_kind="thread"
        )
    )
    await pg_svc.put_template(_TEMPLATE, replace=False)
    await pg_svc.attach("notes", "closer", AttachBody(path=[]))
    monkeypatch.setattr("tai42_skeleton.app.instance._app", binding_app(pg_svc))
    return pg_svc


@pytest.fixture
def evaluations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every evaluation of the closing program the binding runtime makes."""
    evaluated: list[str] = []
    run_jq_first = state_binding.run_jq_first

    async def _counted(program: str, *args: Any, **kwargs: Any) -> Any:
        if program == CLOSE_PROGRAM:
            evaluated.append(program)
        return await run_jq_first(program, *args, **kwargs)

    monkeypatch.setattr(state_binding, "run_jq_first", _counted)
    return evaluated


async def _record(svc: StatesService) -> dict[str, Any] | None:
    record = await svc.read("notes", _SUBJECT)
    return None if record is None else record.data


async def _apply(svc: StatesService, binding: StateBinding, *, scope: str | None = "run-1") -> None:
    await apply_binding_updates(binding_app(svc), settled(binding), {}, "done", "door-1", idempotency_scope=scope)


def _in_force(binding: StateBinding) -> DeferredBinding:
    return DeferredBinding(attaches=settled(binding), run_input={}, door_id="door-1", run_delivery_id="rd-1")


class _AddressDownOnce:
    """The tools facet of an address that fails its first fire and takes every later one."""

    def __init__(self) -> None:
        self.told: list[Any] = []
        self._down = True

    async def run_tool(self, key: str, arguments: dict[str, Any]) -> None:
        if self._down:
            self._down = False
            raise ConnectionError("address down")
        self.told.append(arguments["result"])


async def _deliver(deferred: DeferredBinding) -> None:
    await deliver_run_outcome(
        InteractionStore("t"),
        interaction_id="iid-1",
        result="done",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-1",
        candidates=None,
        deferred_binding=deferred,
        follow_up=None,
    )


async def _deliver_past_a_failed_fire(
    deferred: DeferredBinding, monkeypatch: pytest.MonkeyPatch, *, meanwhile: Callable[[], None] = lambda: None
) -> list[Any]:
    """What the address is told once its first fire failed and, after ``meanwhile``, the end was delivered again."""
    address = _AddressDownOnce()
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=address, storage=tai42_app.storage))
    with pytest.raises(ConnectionError, match="address down"):
        await _deliver(deferred)
    meanwhile()
    await _deliver(deferred)
    return address.told


async def test_a_bare_end_is_delivered_after_a_failed_fire_its_updates_evaluated_once(
    notes: StatesService, states_pg: FakeStatesPg, evaluations: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _deliver_past_a_failed_fire(_in_force(closing("notes")), monkeypatch) == ["done"]
    assert (await _record(notes), len(states_pg.writes), len(evaluations)) == ({"closed": True}, 1, 1)


async def test_a_template_s_program_is_evaluated_once_across_a_redelivery(
    notes: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _deliver_past_a_failed_fire(_in_force(_CLOSING_TEMPLATE), monkeypatch) == ["done"]
    assert (await _record(notes), len(states_pg.writes)) == ({"closed": True}, 1)


async def test_an_end_is_delivered_again_though_the_texts_its_binding_was_settled_by_are_gone(
    notes: StatesService, states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = {"when": ".open", "whose": _SUBJECT.model_dump_json()}
    storage = SimpleNamespace(resource_manager=FakeTemplateRenderer(texts))
    app: Any = SimpleNamespace(states=notes, storage=storage, on_serving_loop=lambda: False)
    monkeypatch.setattr("tai42_skeleton.app.instance._app", app)
    (attach,) = closing("notes").states
    by_id = {"scope_expr": TemplatedText(id="when"), "subject_expr": TemplatedText(id="whose")}
    settling = run_attaches(StateBinding(states=[attach.model_copy(update=by_id)]), owner="alice")
    async with door_run(app, settling, {"open": True}, "door-1", run_delivery_id="rd-1") as run:
        deferred = current_deferred_binding()
        run.observe_park()
    assert deferred is not None

    assert await _deliver_past_a_failed_fire(deferred, monkeypatch, meanwhile=texts.clear) == ["done"]

    assert (await _record(notes), len(states_pg.writes)) == ({"closed": True}, 1)


async def test_an_input_s_updates_applied_again_under_it_are_evaluated_once(
    notes: StatesService, states_pg: FakeStatesPg, evaluations: list[str]
) -> None:
    context = StateContext(
        door="hook", candidates=SubjectCandidates(target_kind="agent", target_name="helper"), thread=None
    )
    bound = BoundInput(InputBinding(attaches=settled(closing("notes")), state_context=context), ShapedInput(text="hi"))

    for _ in range(2):
        await bound.apply_updates(binding_app(notes), "done", input_id="in-1", answers_reply=True)

    assert (await _record(notes), len(states_pg.writes), len(evaluations)) == ({"closed": True}, 1, 1)


async def test_a_live_apply_has_no_scope_and_is_evaluated_each_time(notes: StatesService) -> None:
    await _apply(notes, close_then_reopen("notes"), scope=None)
    await _apply(notes, close_then_reopen("notes"), scope=None)

    assert await _record(notes) == {"closed": True, "reopened": True}
