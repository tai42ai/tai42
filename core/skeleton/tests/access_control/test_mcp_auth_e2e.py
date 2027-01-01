"""End-to-end: the access-control stack is the one gate of a main MCP endpoint.

fastmcp mounts the main ``/mcp`` and ``/sse`` endpoints behind a gate of its own, which
refuses a request with no ``Authorization`` header; the platform's assembly takes it off.
This stands the REAL :class:`AuthAdapter` middleware chain in front of an endpoint mounted
and assembled that way: a valid key in the key header must reach the endpoint, an invalid
or missing key must be rejected 401.
"""

from __future__ import annotations

import pytest
from fastmcp.server.auth.middleware import RequireAuthMiddleware
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Mount
from starlette.testclient import TestClient
from tai42_contract.access_control import OWNER_USER_ID_CLAIM
from tai42_identity_redis.settings import redis_identity_settings
from tai42_kit.utils.data.string_util import hash_api_key

from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.transport_stream import take_off_library_gate

from .conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

_VALID_KEY = "valid-key"
_MCP_SCOPE = "mcp-scope"


async def _endpoint(scope, receive, send) -> None:
    await PlainTextResponse("mcp-ok")(scope, receive, send)


def _client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    settings = AccessControlSettings()
    identity_key = redis_identity_settings().record_key(hash_api_key(_VALID_KEY))
    # The identity record hash + the version counter stay on Redis; the route and
    # the enforced policy body come from the Postgres store. No context is seeded —
    # an absent context hash reads as the empty live view via ``HGETALL``.
    fake = FakeRedis(
        hashes={
            # Every api key belongs to a principal, so the record carries the owner claim.
            identity_key: {"user_id": "u1", "description": "d", "owner_user_id": "owner1"},
        },
    )
    pg = FakeAccessControlPg()
    pg.add_route("/mcp", _MCP_SCOPE)
    pg.add_policy("u1", scopes=[_MCP_SCOPE], policy_data={OWNER_USER_ID_CLAIM: "owner1"})
    # The owner principal's policy caps the key at request time (a ["*"] owner caps nothing).
    pg.add_policy("owner1", scopes=["*"])
    install_access_control_stores(monkeypatch, pg, fake)

    # fastmcp's own mount of an authenticated transport, then the platform's assembly step.
    guarded = RequireAuthMiddleware(_endpoint, required_scopes=[])
    app = Starlette(routes=[Mount("/mcp", app=guarded)], middleware=AuthAdapter(settings).get_middleware())
    take_off_library_gate(app)
    return TestClient(app)


def test_mcp_admits_valid_key(monkeypatch: pytest.MonkeyPatch, bound_app) -> None:
    client = _client(monkeypatch)
    resp = client.get("/mcp", headers={"X-Api-Key": _VALID_KEY})
    assert resp.status_code == 200
    assert resp.text == "mcp-ok"


def test_mcp_rejects_invalid_key(monkeypatch: pytest.MonkeyPatch, bound_app) -> None:
    client = _client(monkeypatch)
    resp = client.get("/mcp", headers={"X-Api-Key": "bogus"})
    assert resp.status_code == 401


def test_mcp_rejects_missing_key(monkeypatch: pytest.MonkeyPatch, bound_app) -> None:
    client = _client(monkeypatch)
    # No ``X-Api-Key`` header at all: the real auth chain rejects the caller 401,
    # the same as an invalid key — the endpoint is never reached without a key.
    resp = client.get("/mcp")
    assert resp.status_code == 401
