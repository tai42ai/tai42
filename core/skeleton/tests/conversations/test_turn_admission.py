"""Every door that schedules a turn refuses during a config reload, before anything is written.

The turn entry points — the channel ``accept``, the api-door ``submit_api_message`` and the
event-door ``submit_event`` among them — refuse first with the retriable contract ``ServerReloadingError``, so a
channel door (a plugin's included) answers the reload ``503`` through the app's error handler and no
record, claim or caps slot is left behind.

The hourly cap of the api and event doors counts a deferred call of a pending save on the conversation it
enters, and every other submission on its caller.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient
from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission
from tai42_contract.errors import ErrorKind, ServerReloadingError, error_kind

import tai42_skeleton.conversations as conversations
from tai42_skeleton.app.reload_gate import REJECT_MESSAGE
from tai42_skeleton.conversations.caps import AddressRateLimitedError, TurnCaps
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import admission, api_door, event_door, intake
from tai42_skeleton.states.outbox.drain import outbox_apply_scope

from .conftest import _tool_api_route, fixed_settings


def _untouchable(*_args, **_kwargs):
    raise AssertionError("a refused turn must read or write nothing")


@pytest.fixture
def reloading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the reload gate, and make every store, route and caps read a loud failure."""
    monkeypatch.setattr(admission, "reload_gate", SimpleNamespace(reloading=True))
    for module in (intake, api_door, event_door):
        monkeypatch.setattr(module.cache, "get_conversations_manager", _untouchable)
        if hasattr(module, "get_turn_caps"):
            monkeypatch.setattr(module, "get_turn_caps", _untouchable)


async def _never_connected() -> bool:
    return False


async def test_accept_refuses_while_reloading(reloading) -> None:
    with pytest.raises(ServerReloadingError, match="reloading") as excinfo:
        await intake.accept(
            "synthetic",
            "line-1",
            "addr-1",
            "addr-1",
            "hello",
            "provider-1",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
    assert error_kind(excinfo.value) is ErrorKind.UNAVAILABLE


async def test_submit_api_message_refuses_while_reloading(reloading) -> None:
    with pytest.raises(ServerReloadingError):
        await api_door.submit_api_message(
            "synthetic-route", "user-1", "hello", "caller-1", 0, client_connected=_never_connected
        )


async def test_submit_event_refuses_while_reloading(reloading) -> None:
    submission = ConversationEventSubmission(
        thread_id="bridge:synthetic-route:addr-1", event=ConversationEvent(event_id="e-1", kind="ping")
    )
    with pytest.raises(ServerReloadingError):
        await event_door.submit_event("synthetic-route", submission, "caller-1", client_connected=_never_connected)


async def test_the_gate_released_admits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admission, "reload_gate", SimpleNamespace(reloading=False))
    admission.refuse_turn_while_reloading()


def test_a_plugin_channel_door_answers_the_reload_503(reloading) -> None:
    """A neutral channel door that lets the refusal propagate answers the retriable 503."""
    from tai42_skeleton.app.error_envelope import install_error_handlers

    async def synthetic_inbound(request: Request) -> Response:
        try:
            await conversations.accept(
                "synthetic",
                "line-1",
                "addr-1",
                "addr-1",
                "hello",
                "provider-1",
                medium_message_id=None,
                reply_to_medium_message_id=None,
            )
        except (ValueError, LookupError):
            # The channel acknowledges and drops bad input; a reload refusal is neither.
            return JSONResponse({"status": "ignored"})
        return JSONResponse({"status": "accepted"})

    app = Starlette(routes=[Route("/synthetic/inbound", synthetic_inbound, methods=["POST"])])
    install_error_handlers(app)
    response = TestClient(app, raise_server_exceptions=False).post("/synthetic/inbound")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json() == {"error": REJECT_MESSAGE, "reloading": True}


_THREAD = "bridge:tool-api:svc/u-7"


async def test_a_deferred_call_runs_at_the_lines_rate_where_that_is_above_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONVERSATIONS_DEFERRED_TURNS_PER_HOUR", "2")
    route = _tool_api_route().model_copy(update={"turns_per_hour_override": 5})
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    with outbox_apply_scope(9, frozenset(), "me"):
        for _ in range(5):
            admission.admit_caller(caps, route, "svc", _THREAD)
        with pytest.raises(AddressRateLimitedError, match=f"{_THREAD}.* 5/hour"):
            admission.admit_caller(caps, route, "svc", _THREAD)


async def test_a_deferred_call_runs_at_the_setting_where_the_lines_rate_is_below_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CONVERSATIONS_DEFERRED_TURNS_PER_HOUR", "2")
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    route = _tool_api_route()
    caps = TurnCaps(fixed_settings(ConversationsSettings()))
    with outbox_apply_scope(9, frozenset(), "me"):
        for _ in range(2):
            admission.admit_caller(caps, route, "svc", _THREAD)
        with pytest.raises(AddressRateLimitedError, match=f"{_THREAD}.* 2/hour"):
            admission.admit_caller(caps, route, "svc", _THREAD)
    admission.admit_caller(caps, route, "svc", _THREAD)
    with pytest.raises(AddressRateLimitedError, match=r"caller 'svc'.* 1/hour"):
        admission.admit_caller(caps, route, "svc", _THREAD)
