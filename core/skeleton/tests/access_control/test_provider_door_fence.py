"""The marketplace's provider door is for administrators only: each of its routes refuses an editor holding the
seeded editor role, through the full authenticate flow, while the editor still reaches the connect door
and a viewer still reads the connectors' directory."""

from __future__ import annotations

import pytest
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control import policy as policy_module
from tai42_skeleton.access_control.backend import AuthorizationError
from tai42_skeleton.access_control.role_surface import editor_jq, viewer_jq
from tai42_skeleton.access_control.settings import AccessControlSettings

from ._auth_backend import TokenTableVerifier, auth_backend, authenticate_and_decide, http_connection
from .conftest import FakeRedis

_VENDOR_APP = "/api/marketplace/items/acme/connectors/acme/vendor-app"
_DOOR = [
    ("POST", "/api/marketplace/discover"),
    ("PUT", _VENDOR_APP),
    ("GET", _VENDOR_APP),
    ("DELETE", _VENDOR_APP),
    ("GET", f"{_VENDOR_APP}/discovery"),
]


@pytest.fixture
async def roles(monkeypatch, bound_app, pg):
    import tai42_skeleton.versioning as versioning_module
    from tai42_skeleton.access_control import role_grants as role_grants_module
    from tai42_skeleton.access_control.role_gate import reset_route_index
    from tai42_skeleton.access_control.role_surface import seed_default_roles

    from .._fakes.memory_versioned_store import MemoryVersionedStore

    bound_app.http = object()
    mem = MemoryVersionedStore()
    monkeypatch.setattr(versioning_module, "versioned_store", lambda: mem)
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "secret")
    role_grants_module.reset_role_grants_cache()
    reset_route_index()
    await seed_default_roles()
    pg.add_policy("ed", scopes=["*"], condition={"content": editor_jq()}, policy_data={"role": "editor"})
    pg.add_policy("vw", scopes=["*"], condition={"content": viewer_jq()}, policy_data={"role": "viewer"})
    pg.add_policy("root", scopes=["*"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    return auth_backend(TokenTableVerifier({"ed": "ed", "vw": "vw", "root": "root"}), AccessControlSettings())


@pytest.mark.parametrize(("method", "path"), _DOOR)
async def test_an_editor_is_refused_every_door_route(roles, method: str, path: str) -> None:
    from tai42_skeleton.access_control.role_gate import DenialCause

    with pytest.raises(AuthorizationError) as denied:
        await authenticate_and_decide(roles, http_connection({"Authorization": "Bearer ed"}, path=path, method=method))
    assert denied.value.cause is DenialCause.HARD_FENCE


@pytest.mark.parametrize(("method", "path"), _DOOR)
async def test_an_administrator_passes_every_door_route(roles, method: str, path: str) -> None:
    _creds, user = await authenticate_and_decide(
        roles, http_connection({"Authorization": "Bearer root"}, path=path, method=method)
    )
    assert user.is_authenticated


async def test_an_editor_still_reaches_the_connect_door_and_a_viewer_the_catalog(roles) -> None:
    _creds, editor = await authenticate_and_decide(
        roles, http_connection({"Authorization": "Bearer ed"}, path="/api/connections/start", method="POST")
    )
    assert editor.is_authenticated
    _creds, viewer = await authenticate_and_decide(
        roles, http_connection({"Authorization": "Bearer vw"}, path="/api/connections/connectors", method="GET")
    )
    assert viewer.is_authenticated
