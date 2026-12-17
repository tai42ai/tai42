"""Switching an agent kind on or off is an administrator's act: the agents-entries add and remove refuse
an editor holding the seeded editor role, through the full authenticate flow, as every fenced route
refuses, and pass an administrator; the editor still writes the manifest's tools entries."""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.backend import AuthorizationError

from ._auth_backend import authenticate_and_decide, http_connection

_AGENTS_ENTRIES = [
    ("POST", "/api/agents-config/entries"),
    ("DELETE", "/api/agents-config/entries/acme-agent"),
]


@pytest.mark.parametrize(("method", "path"), _AGENTS_ENTRIES)
async def test_an_editor_is_refused_each_agents_entries_route(
    role_holders_auth_backend, method: str, path: str
) -> None:
    from tai42_skeleton.access_control.role_gate import DenialCause

    with pytest.raises(AuthorizationError) as denied:
        await authenticate_and_decide(
            role_holders_auth_backend, http_connection({"Authorization": "Bearer ed"}, path=path, method=method)
        )
    assert denied.value.cause is DenialCause.HARD_FENCE


@pytest.mark.parametrize(("method", "path"), _AGENTS_ENTRIES)
async def test_an_administrator_passes_each_agents_entries_route(
    role_holders_auth_backend, method: str, path: str
) -> None:
    _creds, user = await authenticate_and_decide(
        role_holders_auth_backend, http_connection({"Authorization": "Bearer root"}, path=path, method=method)
    )
    assert user.is_authenticated


async def test_an_editor_still_writes_the_manifest_tools_entries(role_holders_auth_backend) -> None:
    _creds, editor = await authenticate_and_decide(
        role_holders_auth_backend,
        http_connection({"Authorization": "Bearer ed"}, path="/api/tools-config/entries", method="POST"),
    )
    assert editor.is_authenticated
