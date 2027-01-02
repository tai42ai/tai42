"""A ``free`` ask given a ``schema`` stores it, and a resume whose answer does not conform is refused."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import (
    AnswerMismatchError,
    ResumeItem,
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import tool_call_frame
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_due, continuation_frame
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.manifest import Manifest

from .._fakes.mcp_surface import clean_server, remove_every_surface_tool
from .._interactions_store import configure_interactions_store, wire_ask_client, wire_ask_settings
from ._continuation_support import bind_no_identity

_MOD = "tests.app._fixtures.resume_tool"
_INTEGER = {"type": "integer"}

pytestmark = pytest.mark.usefixtures(clean_server.__name__)


def _context() -> StateContext:
    candidates = SubjectCandidates(target_kind="tool", target_name="t", by_kind={"person": "pA"})
    return StateContext(
        door="api:conversations-messages", candidates=candidates, thread=None, actor="u-1", turn_id="t-1"
    )


@pytest.fixture(autouse=True)
def settings(monkeypatch, fake_redis, fake_client_ctx) -> InteractionsSettings:
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    wire_ask_client(monkeypatch, fake_client_ctx)
    wire_ask_settings(monkeypatch, settings)
    for module in (visit_module, continuation_module, continuation_due):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    return settings


async def _park_free_caller_ask(schema: dict[str, Any]) -> SuspendedInteraction:
    tool_token = set_resume_continuation_tool("resume_tool")
    id_token = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    try:
        with tool_call_frame(), state_context(_context()):
            parked = await ask(
                "pick a number",
                answer_format="free",
                schema=schema,
                to="caller",
                mode="async",
                expiry_at=datetime.now(UTC) + timedelta(hours=1),
            )
    finally:
        reset_execution_identity(id_token)
        reset_resume_continuation_tool(tool_token)
    assert isinstance(parked, SuspendedInteraction)
    return parked


async def _resume(parked: SuspendedInteraction, payload: Any) -> None:
    await remove_every_surface_tool()
    manifest = Manifest.model_validate({"tools": [{"title": "resume", "module": _MOD}]})
    async with instance.app.app_context(manifest):
        with state_context(_context()):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id=parked.interaction_id, payload=payload)],
                start=None,
                extras={},
            )


async def test_a_free_ask_stores_its_schema(settings, fake_redis):
    parked = await _park_free_caller_ask(_INTEGER)

    stored = await InteractionStore(settings.key_prefix).get_state(fake_redis, parked.interaction_id)

    assert stored is not None
    assert stored.request.format_payload == {"schema": _INTEGER}


async def test_a_resume_with_an_answer_outside_the_free_schema_is_refused(settings):
    parked = await _park_free_caller_ask(_INTEGER)

    with pytest.raises(AnswerMismatchError) as refused:
        await _resume(parked, "not an integer")

    assert str(refused.value) == "answer does not match schema: 'not an integer' is not of type 'integer'"


@pytest.mark.parametrize("dialect", [{}, {"$schema": "http://json-schema.org/draft-07/schema#"}])
async def test_a_decimal_step_is_judged_by_the_number_as_written(settings, dialect: dict[str, str]):
    parked = await _park_free_caller_ask(
        {**dialect, "properties": {"amount": {"anyOf": [{**dialect, "multipleOf": 0.01}]}}}
    )

    with pytest.raises(AnswerMismatchError):
        await _resume(parked, {"amount": 19.995})
    await _resume(parked, {"amount": 19.99})
