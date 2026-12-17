"""The marketplace's provider door is for administrators only: each of its routes refuses an editor holding the
seeded editor role, through the full authenticate flow, while the editor still reaches the connect door
and a viewer still reads the connectors' directory."""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.backend import AuthorizationError

from ._auth_backend import authenticate_and_decide, http_connection

_VENDOR_APP = "/api/marketplace/items/acme/connectors/acme/vendor-app"
_DOOR = [
    ("POST", "/api/marketplace/discover"),
    ("PUT", _VENDOR_APP),
    ("GET", _VENDOR_APP),
    ("DELETE", _VENDOR_APP),
    ("GET", f"{_VENDOR_APP}/discovery"),
]


@pytest.mark.parametrize(("method", "path"), _DOOR)
async def test_an_editor_is_refused_every_door_route(role_holders_auth_backend, method: str, path: str) -> None:
    from tai42_skeleton.access_control.role_gate import DenialCause

    with pytest.raises(AuthorizationError) as denied:
        await authenticate_and_decide(
            role_holders_auth_backend, http_connection({"Authorization": "Bearer ed"}, path=path, method=method)
        )
    assert denied.value.cause is DenialCause.HARD_FENCE


@pytest.mark.parametrize(("method", "path"), _DOOR)
async def test_an_administrator_passes_every_door_route(role_holders_auth_backend, method: str, path: str) -> None:
    _creds, user = await authenticate_and_decide(
        role_holders_auth_backend, http_connection({"Authorization": "Bearer root"}, path=path, method=method)
    )
    assert user.is_authenticated


async def test_an_editor_still_reaches_the_connect_door_and_a_viewer_the_catalog(role_holders_auth_backend) -> None:
    _creds, editor = await authenticate_and_decide(
        role_holders_auth_backend,
        http_connection({"Authorization": "Bearer ed"}, path="/api/connections/start", method="POST"),
    )
    assert editor.is_authenticated
    _creds, viewer = await authenticate_and_decide(
        role_holders_auth_backend,
        http_connection({"Authorization": "Bearer vw"}, path="/api/connections/connectors", method="GET"),
    )
    assert viewer.is_authenticated
