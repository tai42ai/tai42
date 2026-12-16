"""Switching an agent kind on or off is an administrator's act: the agents-entries add and remove refuse
an editor holding the seeded editor role, through the full authenticate flow, as every fenced route
refuses, and pass an administrator; the editor still writes the manifest's tools entries."""

from __future__ import annotations

import pytest
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.access_control import policy as policy_module
from tai42_skeleton.access_control.backend import AuthorizationError
from tai42_skeleton.access_control.role_surface import editor_jq
from tai42_skeleton.access_control.settings import AccessControlSettings

from ._auth_backend import TokenTableVerifier, auth_backend, authenticate_and_decide, http_connection
from .conftest import FakeRedis

_AGENTS_ENTRIES = [
    ("POST", "/api/agents-config/entries"),
    ("DELETE", "/api/agents-config/entries/acme-agent"),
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
    pg.add_policy("root", scopes=["*"])
    monkeypatch.setattr(policy_module, "client_ctx", client_ctx_yielding(FakeRedis()))
    return auth_backend(TokenTableVerifier({"ed": "ed", "root": "root"}), AccessControlSettings())


@pytest.mark.parametrize(("method", "path"), _AGENTS_ENTRIES)
async def test_an_editor_is_refused_each_agents_entries_route(roles, method: str, path: str) -> None:
    from tai42_skeleton.access_control.role_gate import DenialCause

    with pytest.raises(AuthorizationError) as denied:
        await authenticate_and_decide(roles, http_connection({"Authorization": "Bearer ed"}, path=path, method=method))
    assert denied.value.cause is DenialCause.HARD_FENCE


@pytest.mark.parametrize(("method", "path"), _AGENTS_ENTRIES)
async def test_an_administrator_passes_each_agents_entries_route(roles, method: str, path: str) -> None:
    _creds, user = await authenticate_and_decide(
        roles, http_connection({"Authorization": "Bearer root"}, path=path, method=method)
    )
    assert user.is_authenticated


async def test_an_editor_still_writes_the_manifest_tools_entries(roles) -> None:
    _creds, editor = await authenticate_and_decide(
        roles, http_connection({"Authorization": "Bearer ed"}, path="/api/tools-config/entries", method="POST")
    )
    assert editor.is_authenticated
