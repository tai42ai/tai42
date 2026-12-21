"""The process app over an in-process question store, its states facet recording the writes it is asked to make.

Runs are started, questions answered and given up on, and resumes driven by the platform itself.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import reset_request_user_id, set_request_user_id
from tai42_contract.interactions import (
    InteractionRequest,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.states import StateAttach, StateBinding, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import giveup_delivery
from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import interactions as ops

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.states_facet_writes import RecordingStatesFacet
from .._interactions_store import configure_interactions_store
from ._continuation_support import (
    await_continuation_tasks,
    bind_identity_without_authentication,
    make_wired,
    owe_parked_continuation,
    visit_state_context,
)
from ._neutral_driver import neutral_driver


def writes_its_result() -> StateBinding:
    """A binding whose update keeps the whole result it reads."""
    return StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(
                    content='{target_kind: "agent", target_name: "a", kind: "thread", key: "t"}'
                ),
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .}]'))],
            )
        ]
    )


def written(*results: Any) -> list[Any]:
    """The writes :func:`writes_its_result` makes over ``results``, in order."""
    return [("__custom__", [{"op": "set", "path": ["last"], "value": result}]) for result in results]


@contextmanager
def a_caller_that_resumes_with(resume_tool: str) -> Iterator[None]:
    """A door's context and identity, under which what is asked is resumed by ``resume_tool``."""
    driver = set_resume_continuation_tool(resume_tool)
    identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    try:
        with state_context(visit_state_context()):
            yield
    finally:
        reset_execution_identity(identity)
        reset_resume_continuation_tool(driver)


class RecordedStatesPlatform:
    """The running app, its question store and what its states facet was asked to write."""

    def __init__(self, wired: SimpleNamespace, states: RecordingStatesFacet) -> None:
        self.wired = wired
        self.states = states

    async def question(self, interaction_id: str) -> InteractionRequest:
        """The question stored under ``interaction_id``."""
        state = await self.wired.store.get_state(self.wired.fake, interaction_id)
        assert state is not None
        return state.request

    async def answer(self, question: InteractionRequest) -> None:
        """A person answers ``question``, and the resume it fires ends."""
        user = set_request_user_id("alice")
        try:
            with bound_caller_identity("alice", is_admin=True):
                answered = await ops.answer_interaction(question.interaction_id, "yes")
        finally:
            reset_request_user_id(user)
        assert answered["status"] == "answered"
        await await_continuation_tasks()

    async def give_up(self, question: InteractionRequest, end: Any) -> list[str]:
        """Give up on ``question``, its run ending with ``end``; the questions the driver was asked to end."""
        asked: list[str] = []

        async def _gives_up(interaction_id: str, _failure: ParkGiveUpFailure) -> Any:
            asked.append(interaction_id)
            return end

        await neutral_driver(question.continuation_tool or "resume_tool", give_up_with=_gives_up).park(
            question.interaction_id
        )
        due = await owe_parked_continuation(self.wired, question)
        await giveup_delivery.deliver_park_giveup(self.wired.store, due, at_bound=False)
        return asked

    async def owed(self, question: InteractionRequest) -> bool:
        """Whether the resume of ``question`` is still owed."""
        return await self.wired.store.continuation_due_present(self.wired.fake, question.interaction_id)


@asynccontextmanager
async def recorded_states_platform(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any
) -> AsyncIterator[RecordedStatesPlatform]:
    """Start the app with no tool, its access control off."""
    configure_interactions_store(monkeypatch)
    wired = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    for module in (reaction_module, visit_module):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)
    bind_identity_without_authentication(monkeypatch)
    set_execution_gate(monkeypatch, enable=False)
    states = RecordingStatesFacet(record={})
    async with app.app_context(Manifest.model_validate({})):
        states.patch_onto(app._states_facet, monkeypatch)
        yield RecordedStatesPlatform(wired, states)
