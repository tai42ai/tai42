"""A definition door refuses an attach the stored records do not fit without telling what they hold.

Each door that saves a state binding is driven over HTTP as a caller whose grants reach that door and no
``/api/states`` route: the answer is a 409 naming the state and the template, and nothing of a record.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from tai42_contract.states.models import StateSubject, WriteOrigin

from tai42_skeleton.access_control.role_gate import grant_map_admits, reset_route_index, resolve_route_meta
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import instance
from tai42_skeleton.authz import execution
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations import conversations as conversation_ops
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.operations import schedules as schedules_ops
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService

from ..conversations.fake_config_redis import FakeConfigRedis, make_config_client_ctx
from ..states.fake_service_store import FakeStatesStore
from ..tools._binding_save_fixtures import STATE, TEMPLATE, Stored, binding, template
from .test_presets import emit, pg  # noqa: F401  (the preset store fixtures)

_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="+15550001111")
_STORED_TEXT = "my private sentence"
_GRANTS = {"presets": "write", "hooks": "write", "schedules": "write", "conversations": "write"}
_BINDING = binding(templates=[TEMPLATE]).model_dump(mode="json", exclude_none=True)
_DOORS = {
    "preset": (
        "POST",
        "/api/presets",
        {"name": "p", "base_tool": "weather", "description": "d", "state_binding": _BINDING},
    ),
    "hook": (
        "POST",
        "/api/hooks",
        {"name": "h", "topic": "events", "tool": "weather", "execution_key": "k-fire", "state_binding": _BINDING},
    ),
    "schedule": ("POST", "/api/schedules", {"tool_name": "weather", "tool_kwargs": {}, "state_binding": _BINDING}),
    "target config": (
        "PUT",
        "/api/conversation-configs/tool/weather",
        {"state_binding": _BINDING},
    ),
}


class _GrantedCaller:
    """Admits a request by the role gate's decision over the caller's grants."""

    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        meta = resolve_route_meta(scope["path"], scope["method"])
        assert meta is not None, f"{scope['method']} {scope['path']} did not resolve"
        if grant_map_admits(meta, scope["method"], _GRANTS)[0]:
            await self._app(scope, receive, send)
            return
        await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)


def _routes() -> list[Route]:
    from tai42_skeleton.routers import conversations, hooks, presets, schedules

    return [
        Route("/api/presets", presets.create_preset, methods=["POST"]),
        Route("/api/hooks", hooks.register_hook, methods=["POST"]),
        Route("/api/schedules", schedules.create_schedule, methods=["POST"]),
        Route(
            "/api/conversation-configs/{target_kind}/{target_name}",
            conversations.set_conversation_config,
            methods=["PUT"],
        ),
    ]


def _conversations() -> ConversationsSettings:
    return ConversationsSettings.model_validate({"redis": {"redis_url": "redis://localhost:1/0"}})


@pytest.fixture
def definition_stores(monkeypatch: pytest.MonkeyPatch, pg, emit) -> None:  # noqa: F811
    """The four doors' own stores, the access-control seams the doors consult, and a scheduling backend."""

    def open_gate() -> AccessControlSettings:
        return AccessControlSettings(enable=False)

    monkeypatch.setattr(authority, "access_control_settings", open_gate)
    monkeypatch.setattr(execution, "access_control_settings", open_gate)
    Stored(monkeypatch, [])
    monkeypatch.setattr(target_config_module, "client_ctx", make_config_client_ctx(FakeConfigRedis()))
    monkeypatch.setattr(
        conversation_ops, "get_conversations_manager", lambda: RedisConversationsManager(_conversations())
    )
    hooks_manager = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: hooks_manager)

    async def present() -> bool:
        return True

    monkeypatch.setattr(schedules_ops, "_scheduling_backend_present", present)


@asynccontextmanager
async def _caller(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[httpx.AsyncClient, StatesService]]:
    """The live app over an in-memory states store: a client bound to the granted caller, and the states service."""
    manifest = Manifest.model_validate(
        {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather"]}]}
    )
    async with instance.app.app_context(manifest):
        monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
        service = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
        monkeypatch.setattr(instance.app._serving_core, "_states_service", service)
        reset_route_index()
        transport = httpx.ASGITransport(app=_GrantedCaller(Starlette(routes=_routes())))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, service


@pytest.mark.parametrize("door", _DOORS)
async def test_a_door_tells_a_caller_without_states_access_nothing_a_record_holds(
    monkeypatch: pytest.MonkeyPatch, definition_stores, door: str
) -> None:
    method, path, body = _DOORS[door]
    async with _caller(monkeypatch) as (client, service):
        await service.put_declaration(STATE)
        await service.put_template(template("free"), replace=False)
        await service.replace(STATE.name, _SUBJECT, {"n": 1, TEMPLATE: _STORED_TEXT}, origin=WriteOrigin())

        refused = await client.get(f"/api/states/{STATE.name}")
        answer = await client.request(method, path, json=body)
        attached = await service.list_attachments(STATE.name)

    assert attached == []
    assert refused.status_code == 403
    assert answer.status_code == 409, answer.text
    told = json.dumps(answer.json())
    assert STATE.name in told
    assert TEMPLATE in told
    assert "attach the template on the state itself first, with a migration program" in told
    for untold in (_STORED_TEXT, _SUBJECT.key, "reasons", "give a migration"):
        assert untold not in told
