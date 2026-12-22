"""A model call through its door with access control on: the dispatch is decided on the door's own route, admitting a
caller whose scope covers it and refusing one whose scope does not."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.states import StateContext
from tai42_kit.utils.state_context import state_context

import tai42_skeleton.routers.model_call as router
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.app.instance import app as platform_app
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.manifest import Manifest

from .._fakes.access_control_gate import set_access_control
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.scripted_chat import answer
from .._http_requests import http_request
from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores
from ..operations.model_call._rig import RigStores, bind_rig_stores

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "preset_manager_restored")

_DOOR = StateContext(door="api:model-call", candidates=None, thread=None)
_ROUTE = "/api/model-call"
_SCOPE = "model"


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> RigStores:
    bound = RigStores()
    bind_rig_stores(monkeypatch, bound)
    return bound


@pytest.fixture(autouse=True)
def runs(monkeypatch: pytest.MonkeyPatch) -> RecordingRunIndexStore:
    return install_run_index_store(monkeypatch, RecordingRunIndexStore())


@pytest.fixture(autouse=True)
def access_control(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on; the door's route takes ``model``, which ``alice`` holds and ``bob`` does not."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    pg.add_route(_ROUTE, _SCOPE)
    pg.add_policy("alice", scopes=[_SCOPE])
    pg.add_policy("bob", scopes=["other"])
    install_access_control_stores(monkeypatch, pg, FakeRedis())
    reset_route_index()


@asynccontextmanager
async def _door_served_to(principal: str) -> AsyncIterator[None]:
    """The platform serving the model call's door, its dispatches acting as ``principal``."""
    manifest = Manifest.model_validate({"routers_modules": [router.__name__]})
    async with platform_app.app_context(manifest):
        identity = CallerIdentity(user_id=principal, principal=principal, key_fingerprint="")
        with execution_identity_scope(identity), state_context(_DOOR):
            yield


async def _called(principal: str) -> tuple[int, Any]:
    body = json.dumps({"input": {"text": "hi"}}).encode()
    request = http_request("POST", _ROUTE, body=body, headers={"content-type": "application/json"})
    async with _door_served_to(principal):
        response = await router.call_model(request)
    return response.status_code, json.loads(bytes(response.body))


async def test_a_caller_whose_scope_covers_the_door_gets_the_answer(stores: RigStores) -> None:
    stores.script(answer("hello"))
    status, body = await _called("alice")
    assert status == 200, body
    assert body["data"]["answer"] == "hello"


async def test_a_caller_whose_scope_misses_the_door_is_refused(stores: RigStores) -> None:
    model = stores.script(answer("hello"))
    status, body = await _called("bob")
    assert status == 403, body
    assert "insufficient scope" in body["error"]
    assert model.sent == []
