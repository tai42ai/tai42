"""A form's reaction handler that holds a state binding and starts a tool that asks a person.

The reaction continues the call chain of the form and starts no run: the binding's updates read the handler's own
result, once, and the question left below it is another run's, which is resumed and ends as any other.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import pytest
from tai42_contract.interactions import (
    InteractionRequest,
    ResumeItem,
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.tools import TOOL_META_PAUSES, tool_call_frame
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app.instance import app
from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.run_completion import run_completion_id

from .._fakes.mcp_surface import clean_server
from ._continuation_support import visit_state_context
from ._recorded_states_platform import (
    RecordedStatesPlatform,
    a_caller_that_resumes_with,
    recorded_states_platform,
    writes_its_result,
    written,
)

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "door_context"),
    pytest.mark.usefixtures(clean_server.__name__),
]

FORM_UPDATE = {"values": {"name": "Al"}}
WRITTEN = written(FORM_UPDATE)


class _Handlers:
    """The form's tool, the tool that asks a person and the two handlers, with the runs resumed and the questions
    left."""

    def __init__(self, platform: RecordedStatesPlatform) -> None:
        self.platform = platform
        self.resumed: list[str] = []
        self.left: list[str] = []

    async def serve(self) -> None:
        """Register the form's tool, the tool that asks a person and the two handlers."""
        soon = datetime.now(UTC) + timedelta(hours=1)

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def resume_tool(interaction_id: str, ask_result: dict, answered_by: str) -> str:
            """End the run that asked."""
            self.resumed.append(interaction_id)
            return "the asking run's end"

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def ask_form(handler: str, to: Literal["user", "caller"]) -> Any:
            """Ask with a form that reacts."""
            return await ask(
                "fill",
                answer_format="form",
                mode="async",
                expiry_at=soon,
                schema={"type": "object", "properties": {"name": {"type": "string"}}},
                to=to,
                reaction_tool=handler,
                reactions={"field_changed": ["name"], "submitted": True},
            )

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def asks() -> Any:
            """Ask a person."""
            return await ask("ok?", mode="async", expiry_at=soon)

        @app.tools.tool(force=True)
        async def reacts(interaction_id: str, event: dict, values: dict) -> dict:
            """Start the tool that asks, and update the form."""
            driver = set_resume_continuation_tool("resume_tool")
            try:
                self.left.append((await app.tools.run_tool("asks", {})).interaction_id)
            finally:
                reset_resume_continuation_tool(driver)
            return FORM_UPDATE

        await app.preset_manager.register("unbound", "reacts", {}, [], "A handler.", version=1)
        await app.preset_manager.register(
            "bound", "reacts", {}, [], "A handler.", state_binding=writes_its_result(), version=1
        )

    async def form(self, handler: str, *, to: Literal["user", "caller"] = "user") -> str:
        """Ask with a form whose reactions run ``handler``; its question."""
        with a_caller_that_resumes_with("resume_tool"):
            parked = await app.tools.run_tool("ask_form", {"handler": handler, "to": to})
        assert isinstance(parked, SuspendedInteraction)
        return parked.interaction_id

    async def question_left(self) -> InteractionRequest:
        """The one question a reaction left."""
        [left] = self.left
        return await self.platform.question(left)


@pytest.fixture
async def platform(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any
) -> AsyncIterator[RecordedStatesPlatform]:
    async with recorded_states_platform(monkeypatch, fake_redis, fake_client_ctx) as started:
        yield started


@pytest.fixture
async def handlers(platform: RecordedStatesPlatform) -> _Handlers:
    served = _Handlers(platform)
    await served.serve()
    return served


async def _reacted(handlers: _Handlers, handler: str) -> InteractionRequest:
    """The question left by the reaction of a form whose handler is ``handler``."""
    form = await handlers.form(handler)
    update = await reaction_module.react(form, {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
    assert update == FORM_UPDATE
    return await handlers.question_left()


@pytest.mark.parametrize(("handler", "writes"), [("bound", WRITTEN), ("unbound", [])])
async def test_the_question_a_handlers_tool_asks_is_resumed_once_answered(
    platform: RecordedStatesPlatform, handlers: _Handlers, handler: str, writes: list[Any]
) -> None:
    question = await _reacted(handlers, handler)

    await platform.answer(question)

    assert handlers.resumed == [question.interaction_id]
    assert platform.states.applies == writes
    assert not await platform.owed(question)


@pytest.mark.usefixtures("park_drivers_isolated")
@pytest.mark.parametrize(("handler", "writes"), [("bound", WRITTEN), ("unbound", [])])
async def test_a_give_up_on_the_question_a_handlers_tool_asks_ends_it(
    platform: RecordedStatesPlatform, handlers: _Handlers, handler: str, writes: list[Any]
) -> None:
    question = await _reacted(handlers, handler)

    asked = await platform.give_up(question, "the asking run's end")

    assert asked == [question.interaction_id]
    assert question.run_delivery_id is not None
    ended = await platform.wired.store.claim_outcome(platform.wired.fake, run_completion_id(question.run_delivery_id))
    assert ended is not None
    assert ended.result == "the asking run's end"
    assert platform.states.applies == writes
    assert not await platform.owed(question)


async def test_a_form_answered_in_a_tool_turn_keeps_its_handlers_one_write(
    platform: RecordedStatesPlatform, handlers: _Handlers
) -> None:
    form = await handlers.form("bound", to="caller")
    with tool_call_frame(), state_context(visit_state_context()):
        await visit_module.visit(
            target_name="ask_form",
            cancel=[],
            resume=[ResumeItem(id=form, payload={"name": "x"})],
            start=None,
            extras={},
            receives_outcome=True,
        )
    assert handlers.resumed == [form]
    question = await handlers.question_left()

    await platform.answer(question)

    assert handlers.resumed == [form, question.interaction_id]
    assert platform.states.applies == WRITTEN


async def test_a_reaction_inside_an_open_run_leaves_a_question_that_writes_nothing_of_that_run(
    platform: RecordedStatesPlatform, handlers: _Handlers
) -> None:
    form = await handlers.form("unbound")

    @app.tools.tool(force=True)
    async def fills() -> str:
        """Fill a field of the form."""
        await reaction_module.react(form, {"kind": "field_changed", "field": "name"}, {"name": "x"}, locale=None)
        return "the filling run's end"

    await app.preset_manager.register(
        "fills_bound", "fills", {}, [], "A run.", state_binding=writes_its_result(), version=1
    )
    with a_caller_that_resumes_with("resume_tool"):
        assert await app.tools.run_tool("fills_bound", {}) == "the filling run's end"
    question = await handlers.question_left()

    await platform.answer(question)

    assert handlers.resumed == [question.interaction_id]
    assert platform.states.applies == written("the filling run's end")
