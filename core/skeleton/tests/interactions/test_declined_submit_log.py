"""What the tool doors log of a caller resume the form's own submitted check declines: the form and the field, never
the check's sentence, which can repeat what a person typed. What the caller is told stays that sentence."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp import Client
from mcp.types import TextContent
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.retry import RetryLevel, ToolRetry
from tai42_contract.states import StateSubject
from tai42_contract.tools import TOOL_META_PAUSES, ClientToolError
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app.instance import app
from tai42_skeleton.interactions.declined_submit import declined_submit_text
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.operations import tools as tools_ops
from tai42_skeleton.operations.errors import OperationFailedError

from .._fakes.caller_identity import deployment_caller
from .._fakes.mcp_surface import clean_server
from ..tools.conftest import client_tool_handle
from ._continuation_support import visit_state_context
from ._recorded_states_platform import a_caller_that_resumes_with, recorded_states_platform

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context"),
    pytest.mark.usefixtures(clean_server.__name__),
]

_TYPED = "typed-by-a-person"
_SENTENCE = f"submission rejected by the form's submitted check: {{'name': '{_TYPED} is taken'}}"
_OWN = "the undo store is down"
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="person", key="pA")


def _undo() -> None:
    raise ConnectionError(_OWN)


@pytest.fixture
async def form(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> AsyncIterator[str]:
    """An open form asked of the caller, whose submitted check declines every answer and repeats it."""
    async with recorded_states_platform(monkeypatch, fake_redis, fake_client_ctx):

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def resume_tool(interaction_id: str, ask_result: dict, answered_by: str) -> str:
            """End the run that asked."""
            return "the asking run's end"

        @app.tools.tool(force=True)
        async def declines(interaction_id: str, event: dict, values: dict) -> dict:
            """Decline the submitted form."""
            return {"errors": {"name": f"{values['name']} is taken"}}

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def ask_form() -> Any:
            """Ask the caller with a form that checks its submit."""
            return await ask(
                "fill",
                answer_format="form",
                mode="async",
                expiry_at=datetime.now(UTC) + timedelta(hours=1),
                schema={"type": "object", "properties": {"name": {"type": "string"}}},
                to="caller",
                reaction_tool="declines",
                reactions={"submitted": True},
            )

        @app.tools.tool(force=True)
        async def resumes(interaction_id: str, then: str = "passes it on") -> dict:
            """Resume the form with what a person typed; on its refusal, do what ``then`` says."""
            try:
                outcome = await app.interactions.resume_parked(interaction_id, {"name": _TYPED})
            except ValueError as exc:
                if then == "raises from it":
                    raise RuntimeError(f"not resumed: {exc}") from exc
                if then == "fails":
                    _undo()
                if then == "fails in turn":
                    try:
                        _undo()
                    except ConnectionError as down:
                        raise RuntimeError("not undone") from down
                raise
            return outcome.model_dump(mode="json")

        with a_caller_that_resumes_with("resume_tool"):
            parked = await app.tools.run_tool("ask_form", {})
        assert isinstance(parked, SuspendedInteraction)
        yield parked.interaction_id


async def _through_the_run_tool_door(arguments: dict[str, Any], retry: ToolRetry = RetryLevel.NEVER_REACHED) -> str:
    with state_context(visit_state_context()), pytest.raises(OperationFailedError) as answered:
        await tools_ops.run_tool("resumes", arguments, _SUBJECT, retry)
    return answered.value.message


async def _through_the_mcp_edge(arguments: dict[str, Any]) -> str:
    with deployment_caller():
        async with Client(app._fast_mcp) as client:
            answered = await client.call_tool(
                "resumes", arguments, raise_on_error=False, meta={"tai42/subject": _SUBJECT.model_dump(mode="json")}
            )
    assert answered.is_error
    [told] = answered.content
    assert isinstance(told, TextContent)
    return told.text


async def _through_the_in_process_handle(arguments: dict[str, Any]) -> str:
    handle = await client_tool_handle("resumes")
    with state_context(visit_state_context()), pytest.raises(ClientToolError) as answered:
        await handle.invoke(arguments)
    return str(answered.value)


_at_each_door = pytest.mark.parametrize(
    ("call", "logger", "line", "framed"),
    [
        pytest.param(
            _through_the_run_tool_door,
            "tai42_skeleton.operations.tools",
            ("ERROR", "run-tool 'resumes' raised during execution"),
            "",
            id="run-tool",
        ),
        pytest.param(
            _through_the_mcp_edge,
            "tai42_skeleton.tools.mcp_edge",
            ("ERROR", "Error calling tool 'resumes'"),
            "Error calling tool 'resumes': ",
            id="mcp",
        ),
        pytest.param(
            _through_the_in_process_handle,
            "tai42_skeleton.tools.binding.client_tools",
            ("WARNING", "in-process tool 'resumes' failed"),
            "Error calling tool 'resumes': ",
            id="in-process",
        ),
    ],
)


@_at_each_door
@pytest.mark.parametrize(
    ("then", "kind", "told"),
    [
        ("passes it on", "VisitRequestError", _SENTENCE),
        ("raises from it", "RuntimeError", f"not resumed: {_SENTENCE}"),
    ],
    ids=["as raised", "chained"],
)
async def test_a_declined_caller_resume_is_logged_by_its_form_and_field_alone(
    form: str,
    caplog: pytest.LogCaptureFixture,
    call: Callable[[dict[str, Any]], Awaitable[str]],
    logger: str,
    line: tuple[str, str],
    framed: str,
    then: str,
    kind: str,
    told: str,
) -> None:
    caplog.clear()

    assert await call({"interaction_id": form, "then": then}) == f"{framed}{told}"

    level, head = line
    assert [(r.levelname, r.getMessage(), r.exc_info) for r in caplog.records if r.name == logger] == [
        (level, f"{head}: {kind}: the submitted check of form {form} declined fields ['name']", None)
    ]
    assert _TYPED not in caplog.text


@_at_each_door
@pytest.mark.parametrize(
    ("then", "told"),
    [("fails", f"ConnectionError: {_OWN}"), ("fails in turn", "RuntimeError: not undone")],
    ids=["one error", "one from another"],
)
async def test_a_tool_s_own_error_met_over_the_refusal_is_logged_whole_and_the_refusal_by_form_and_field(
    form: str,
    caplog: pytest.LogCaptureFixture,
    call: Callable[[dict[str, Any]], Awaitable[str]],
    logger: str,
    line: tuple[str, str],
    framed: str,
    then: str,
    told: str,
) -> None:
    caplog.clear()

    assert await call({"interaction_id": form, "then": then}) == f"{framed}{told.partition(': ')[2]}"

    level, head = line
    [(logged_at, text)] = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == logger]
    assert logged_at == level
    assert text.startswith(f"{head}: {told}\nTraceback (most recent call last):\n")
    assert "raise ConnectionError(_OWN)" in text
    assert f"\nConnectionError: {_OWN}\n" in text
    assert f"\n{told}\n" in text
    assert text.endswith(
        f"\nraised while this was handled: VisitRequestError: the submitted check of form {form} "
        "declined fields ['name']"
    )
    assert _TYPED not in caplog.text


async def test_the_call_made_once_more_logs_the_refusal_by_its_form_and_field_alone(
    form: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.clear()

    told = await _through_the_run_tool_door({"interaction_id": form}, RetryLevel.RETURNED_FAILURE)

    assert told == _SENTENCE
    [retried] = [r for r in caplog.records if r.name == "tai42_skeleton.tools.retry"]
    assert retried.getMessage().endswith(
        f"; made once more: VisitRequestError: the submitted check of form {form} declined fields ['name']"
    )
    assert retried.exc_info is None
    assert _TYPED not in caplog.text


def test_an_error_raised_from_itself_is_no_declined_submit() -> None:
    error = ValueError("x")
    error.__cause__ = error

    assert declined_submit_text(error) is None
