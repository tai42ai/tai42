"""An ``oauth`` connect started on replica A and completed on replica B against the stub sign-in
service; the stored token is encrypted at rest; a concurrent refresh takes the lock exactly once; a
KEK rotation serves through the decrypt ring and converges."""

from __future__ import annotations

import asyncio

import psycopg
import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.booting import connector_keys
from tai42_e2e.connections import connect_oauth, disconnect_all, set_vendor_app
from tai42_e2e.manifests import IDP_CONNECTOR
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres

pytestmark = pytest.mark.needs(
    "kind:connectors",
    "mutable",
    "helper:idp",
    "store:postgres",
    "topology:replicas",
    "setting:manifest:connectors=e2e_idp",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
    "setting:managed-mcp-server",
)


def _pg(stack: TaiStack) -> psycopg.Connection:
    return connect_stack_postgres(stack.resources)


async def _fresh_idp_connection(stack: TaiStack, oauth_idp: OAuthIdp) -> str:
    """The caller's one ``e2e_idp`` connection, made now: started on A, completed on B."""
    api_a = stack.api(port=stack.port_a)
    await set_vendor_app(api_a, IDP_CONNECTOR, oauth_idp.base_url)
    await disconnect_all(api_a, IDP_CONNECTOR, DEPLOYMENT_PRINCIPAL)
    return await connect_oauth(api_a, stack.api(port=stack.port_b), IDP_CONNECTOR)


async def _resolve(stack: TaiStack, port: int) -> dict:
    async with stack.mcp(port=port) as mcp:
        result = await mcp.call_tool("e2e_resolve_connection", {"connector_id": IDP_CONNECTOR})
    return result.data


async def test_oauth_connect_started_on_a_completed_on_b(connections_stack: TaiStack, oauth_idp: OAuthIdp) -> None:
    connection_id = await _fresh_idp_connection(connections_stack, oauth_idp)

    # The connection the B-completed flow made is visible from A (durable store, not a per-worker cache).
    listed = await connections_stack.api(port=connections_stack.port_a).get(f"/api/connections/{connection_id}")
    assert (listed["connector_id"], listed["way"], listed["kind"], listed["state"]) == (
        IDP_CONNECTOR,
        "signin",
        "oauth",
        "connected",
    )

    # The token is ciphertext at rest: no token the sign-in service issued appears in the stored blob.
    with _pg(connections_stack) as conn, conn.cursor() as cur:
        cur.execute("SELECT encrypted_blob FROM connector_connections WHERE connection_id = %s", (connection_id,))
        row = cur.fetchone()
    assert row is not None, "no connection row was written"
    blob = bytes(row[0])
    assert oauth_idp.issued_access_tokens, "the stub sign-in service issued no access token during the connect"
    for token in oauth_idp.issued_access_tokens:
        assert token.encode() not in blob, "the access token is stored in plaintext (not encrypted at rest)"


@pytest.mark.needs("probe-tools")
async def test_concurrent_refresh_takes_lock_once(connections_stack: TaiStack, oauth_idp: OAuthIdp) -> None:
    # The next-issued access token is already expired, forcing a refresh on use.
    oauth_idp.set_expires_in(-1)
    try:
        await _fresh_idp_connection(connections_stack, oauth_idp)
    finally:
        # A fresh lifetime so the forced refresh yields a non-expired token.
        oauth_idp.set_expires_in(3600)

    # Resolve the expired token concurrently on both replicas: the cross-process connection lock
    # serializes the read-modify-write, so exactly ONE upstream refresh happens and both resolve.
    before = oauth_idp.refresh_count
    results = await asyncio.gather(
        _resolve(connections_stack, connections_stack.port_a),
        _resolve(connections_stack, connections_stack.port_b),
    )
    assert all(r.get("resolved") for r in results), f"a resolve returned no connection: {results}"
    assert oauth_idp.refresh_count == before + 1, (
        f"expected exactly one upstream refresh under the lock, saw {oauth_idp.refresh_count - before}"
    )


# Two rotations each restart both serve replicas and the backend worker in turn: six restart
# readiness waits in one test, more than the package's per-test 120 s holds on a loaded host.
@pytest.mark.timeout(360)
@pytest.mark.needs("probe-tools", "process", "files", "setting:CONNECTORS_KEK")
async def test_kek_rotation_serves_via_ring_and_converges(connections_stack: TaiStack, oauth_idp: OAuthIdp) -> None:
    # Connect under KEK=A, rotate (current=B, previous=[A]): a serving read still resolves through
    # the decrypt ring; the re-encrypt sweep converges; retire A (previous=[]) and the read still
    # works. Fresh tokens (3600 s) keep a serving read a pure decrypt, not a refresh that would
    # re-encrypt under the current key on its own.
    oauth_idp.set_expires_in(3600)
    await _fresh_idp_connection(connections_stack, oauth_idp)
    api_a = connections_stack.api(port=connections_stack.port_a)

    assert (await _resolve(connections_stack, connections_stack.port_a)).get("resolved"), "no resolve before rotation"

    key_a = connections_stack.resources.connectors_kek
    assert key_a is not None
    key_b = connector_keys()["connectors_kek"]
    connections_stack.rotate_connectors_kek(new_kek=key_b, previous=[key_a])
    assert (await _resolve(connections_stack, connections_stack.port_a)).get("resolved"), "no resolve via the ring"

    result = await api_a.post("/api/connections/tokens/reencrypt")
    assert result["failed"] == 0, f"re-encrypt sweep reported failures: {result}"
    assert result["reencrypted"] >= 1, f"sweep re-encrypted nothing: {result}"
    # The vendor app the sign-in was made with is sealed under the same key.
    assert result["clients_failed"] == 0, f"re-encrypt sweep reported failures: {result}"
    assert result["clients_reencrypted"] >= 1, f"sweep re-encrypted no vendor app: {result}"

    connections_stack.rotate_connectors_kek(new_kek=key_b, previous=[])
    assert (await _resolve(connections_stack, connections_stack.port_b)).get("resolved"), (
        "no resolve after the old key was retired — rotation did not converge"
    )
