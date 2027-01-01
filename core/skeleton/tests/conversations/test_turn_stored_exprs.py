"""A tool route's turn is one bind of the route's key over its door contract, its dispatch and its reply mapping.

A route's private stored ``start_expr`` and ``reply_expr`` render through the real use check as the
route's key — on a channel turn, where nothing else is bound, and on an API turn sent by another
principal, whose own identity the turn never renders as. A park inside the turn captures the
route's key, and the late delivery maps its reply in the continuation's re-bind of that capture.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.conversations import ConversationRoute
from tai42_contract.template import TemplatedText
from tai42_kit.utils import render as door_contract_module

from tai42_skeleton.app import instance
from tai42_skeleton.app.build import build_app
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import capture_fire_identity, get_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import route_reply as route_reply_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module
from tai42_skeleton.conversations.turn.outcome import _ResolvedOutcome
from tai42_skeleton.interactions import continuation_frame
from tai42_skeleton.runs.chokepoint import delivery_fire

from .._fakes.caller_identity import bound_caller_identity, caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .conftest import (
    NO_REPLY_WINDOW,
    NO_UNSEEN,
    DeclaresNoRunKind,
    FakeChannel,
    FakeManager,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
)


@asynccontextmanager
async def _binding(runs_as: str, *, bound_fingerprint: str, door: str, owner: str | None = None) -> AsyncIterator[Any]:
    """The route's bind as the builder answers it: the key acting as itself, bound for the body."""
    with execution_identity_scope(caller_identity(runs_as)) as identity:
        yield identity


@pytest.fixture
def files(conversations_env, monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    with tai42_app.bound(build_app()):
        records = stage_gated_stored_files(monkeypatch)
        monkeypatch.setattr(route_identity_module, "bind_execution_identity", _binding)
        stage_stored_file(records, "svc/start", "{word: .message}", owner="svc")
        stage_stored_file(records, "svc/reply", '"mapped " + .', owner="svc")
        yield records


class _Tools(DeclaresNoRunKind):
    def __init__(self) -> None:
        self.ran_as: list[str | None] = []
        self.captured: list[tuple[str | None, str | None]] = []

    async def run_tool(
        self, key: str, arguments: Any, *, offload_sync: bool = False, extras: Any = None, retry: Any = None
    ) -> Any:
        identity = get_execution_identity()
        self.ran_as.append(identity.user_id if isinstance(identity, CallerIdentity) else None)
        self.captured.append(capture_fire_identity())
        return arguments["word"]


async def _turn(
    route: ConversationRoute, monkeypatch: pytest.MonkeyPatch, *, sender: str | None = None
) -> tuple[Any, _Tools]:
    from tai42_skeleton.conversations.turn import accessors as accessors_module

    tools = _Tools()
    monkeypatch.setattr(accessors_module, "_tools", lambda: tools)
    _wire(monkeypatch, FakeManager(route))
    # Every render meets the app's real template manager and use check, over the staged records.
    monkeypatch.setattr(route_reply_module, "tai42_app", instance.app)
    monkeypatch.setattr(door_contract_module, "tai42_app", instance.app)
    thread = f"bridge:{route.route_name}:+15550002222"
    record = record_module._new_record(
        route=route,
        message_id="m-1",
        thread_id=thread,
        client_address="+15550002222",
        caller_principal=sender,
        provider_message_id="PID1",
        inbound_text="hello",
        delivery_status=DeliveryStatus.ACCEPTED,
    )
    outcome, _action = await tool_turn_module._run_tool_turn(
        route,
        "hello",
        thread,
        "+15550002222",
        record=record,
        locales=(),
        batch=overlap_module.Batch(lead=record, members=[record]),
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
    )
    return outcome, tools


def _stored_exprs(route: ConversationRoute) -> ConversationRoute:
    return route.model_copy(
        update={"start_expr": TemplatedText(id="svc/start"), "reply_expr": TemplatedText(id="svc/reply")}
    )


async def test_a_channel_turn_maps_the_route_s_private_stored_exprs_as_the_route_s_key(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome, tools = await _turn(_stored_exprs(_tool_channel_route()), monkeypatch)
    assert isinstance(outcome, _ResolvedOutcome), outcome
    assert [part.message for part in outcome.parts] == ["mapped hello"]
    assert tools.ran_as == ["svc"]
    assert get_execution_identity() is None


async def test_an_api_turn_by_another_sender_maps_the_route_s_exprs_as_the_route_s_key(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    with bound_caller_identity("sender"):
        outcome, tools = await _turn(_stored_exprs(_tool_api_route()), monkeypatch, sender="sender")
    assert isinstance(outcome, _ResolvedOutcome), outcome
    assert [part.message for part in outcome.parts] == ["mapped hello"]
    assert tools.ran_as == ["svc"]


async def test_the_late_delivery_maps_the_reply_in_the_continuation_s_re_bind_of_the_park_s_capture(
    files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED

    route = _stored_exprs(_tool_channel_route())
    _outcome, tools = await _turn(route, monkeypatch)
    [(runs_as, fingerprint)] = tools.captured
    assert runs_as == "svc"
    assert runs_as is not None

    _wire(monkeypatch, FakeManager(route), FakeChannel())
    monkeypatch.setattr(route_reply_module, "tai42_app", instance.app)
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _binding)
    async with continuation_frame.continuation_frame(runs_as, fingerprint, None, ()):
        with delivery_fire("late-1"):
            await completion_delivery_module.deliver_tool_completion(
                thread_id=f"bridge:{route.route_name}:+15550002222",
                route_name=route.route_name,
                client_address="+15550002222",
                completion_id="late-1",
                result="late",
                status=PARK_COMPLETION_SUCCEEDED,
                inbound_kind="message",
                target_name=route.target_name,
            )
    await _settle()
    record = await _store().get_record("late-1")
    assert record is not None
    assert record.answer == "mapped late"
