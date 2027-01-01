"""A definition door attaches the templates its record's state binding declares.

Each door that saves a state binding is driven over HTTP, under the door its route declares, as a caller
whose grants reach that door and no ``/api/states`` route. An attach the stored records do not fit is a 409
naming the state and the template, and nothing of a record. A ``programs`` template not attached yet is
attached and the record stored, the stored schedules read through the scheduling backend on the way.
"""

from __future__ import annotations

import importlib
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
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.access_control.role_gate import grant_map_admits, reset_route_index, resolve_route_meta
from tai42_skeleton.app import instance
from tai42_skeleton.app.attach_validators import register_platform_attach_validators
from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.hooks import cache as hooks_cache
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.middleware.door_deposit import DoorDepositMiddleware
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.states.service import StatesService

from .._fakes.conversation_operations import serve_operations_manager
from .._fakes.states_gate import set_states_service_gate
from ..conversations.fake_config_redis import FakeConfigRedis
from ..states.fake_service_store import FakeStatesStore
from ..tools._binding_save_fixtures import STATE, TEMPLATE, binding, template
from ..versioning.conftest import FakeVersioningPg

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
        {"name": "h", "topic": "events", "target_kind": "tool", "target_name": "weather", "state_binding": _BINDING},
    ),
    "schedule": (
        "POST",
        "/api/schedules",
        {"target_kind": "tool", "target_name": "weather", "tool_kwargs": {}, "state_binding": _BINDING},
    ),
    "target config": (
        "PUT",
        "/api/conversation-configs/tool/weather",
        {"state_binding": _BINDING},
    ),
}
# The read of the record each of those doors stored.
_STORED_AT = {
    "preset": "/api/presets/p",
    "hook": "/api/hooks",
    "target config": "/api/conversation-configs/tool/weather",
}
_SCHEDULE_TOOLS = "tests.app._fixtures.schedule_tools"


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
        Route("/api/presets/{name}", presets.get_preset, methods=["GET"]),
        Route("/api/hooks", hooks.register_hook, methods=["POST"]),
        Route("/api/hooks", hooks.list_hooks, methods=["GET"]),
        Route("/api/schedules", schedules.create_schedule, methods=["POST"]),
        Route(
            "/api/conversation-configs/{target_kind}/{target_name}",
            conversations.set_conversation_config,
            methods=["PUT"],
        ),
        Route(
            "/api/conversation-configs/{target_kind}/{target_name}",
            conversations.get_conversation_config,
            methods=["GET"],
        ),
    ]


def _conversations() -> ConversationsSettings:
    return ConversationsSettings.model_validate({"redis": {"redis_url": "redis://localhost:1/0"}})


@pytest.fixture
def definition_stores(
    monkeypatch: pytest.MonkeyPatch, versioning_pg: FakeVersioningPg, emit: list[str], access_control_off: None
) -> None:
    """The four doors' own stores, access control off, and one manager of each kind for every reader."""
    monkeypatch.setattr(target_config_module, "client_ctx", client_ctx_yielding(FakeConfigRedis()))
    monkeypatch.setattr(
        conversations_cache, "get_conversations_manager", lambda: RedisConversationsManager(_conversations())
    )
    serve_operations_manager(monkeypatch, lambda: RedisConversationsManager(_conversations()))
    hooks_manager = InMemoryHooksManager(HooksSettings())
    for module in (hooks_ops, hooks_cache):
        monkeypatch.setattr(module, "get_hooks_manager", lambda: hooks_manager)


@asynccontextmanager
async def _caller(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[httpx.AsyncClient, StatesService]]:
    """A client bound to the granted caller, and the states service, of the live app.

    The app runs over an in-memory states store and a scheduling backend that stores no schedule.
    """
    manifest = Manifest.model_validate(
        {
            "tools": [
                {"title": "fx", "module": "tests.presets._fixtures", "include": ["weather"]},
                {
                    "title": "sched",
                    "module": _SCHEDULE_TOOLS,
                    "include": ["backend_list_schedules", "backend_delete_schedule"],
                },
            ]
        }
    )
    async with instance.app.app_context(manifest):
        monkeypatch.setattr(importlib.import_module(_SCHEDULE_TOOLS), "store", {})
        set_states_service_gate(monkeypatch, configured=True)
        service = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
        monkeypatch.setattr(instance.app._serving_core, "_states_service", service)
        register_platform_attach_validators()
        reset_route_index()
        transport = httpx.ASGITransport(app=DoorDepositMiddleware(_GrantedCaller(Starlette(routes=_routes()))))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, service


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("door", _DOORS)
async def test_a_door_tells_a_caller_without_states_access_nothing_a_record_holds(
    monkeypatch: pytest.MonkeyPatch, definition_stores, door: str
) -> None:
    method, path, body = _DOORS[door]
    async with _caller(monkeypatch) as (client, service):
        await service.put_declaration(STATE)
        async with bound_view(None):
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


@pytest.mark.parametrize("door", _STORED_AT)
async def test_a_door_attaches_a_programs_template_its_binding_declares_and_stores_the_record(
    monkeypatch: pytest.MonkeyPatch, definition_stores, door: str
) -> None:
    method, path, body = _DOORS[door]
    async with _caller(monkeypatch) as (client, service):
        await service.put_declaration(STATE)
        async with bound_view(None):
            await service.put_template(template("programs"), replace=False)

        answer = await client.request(method, path, json=body)
        attached = await service.list_attachments(STATE.name)
        stored = await client.get(_STORED_AT[door])

    assert answer.status_code in (200, 201), answer.text
    assert [attachment["template"] for attachment in attached] == [TEMPLATE]
    assert stored.status_code == 200, stored.text
    assert TEMPLATE in stored.text
