"""Disconnect of a connection whose stored client is dead or gone, with the REAL client store on Postgres.

The token store and the registry of installed connectors are the service harness's; the client the grant names is read
from the real ``connector_oauth_clients`` table. Opt-in like its ``*_integration.py`` siblings: set
``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres; without them the
test SKIPS VISIBLY.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionGrant, ConnectionRecord
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.connectors.oauth.registration import RegisteredClient
from tai42_skeleton.connectors.service.connection_service import disconnect
from tai42_skeleton.connectors.store.client_store import ConnectorClientStore
from tai42_skeleton.db import skeleton_entry

from ..._real_pg_opt_in import require_real_pg
from ..conftest import CID, make_discovered_descriptor
from ..oauth_fakes import FakeOAuthServer, Reply
from .conftest import install_in_place

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("allow_loopback", "fresh_discovery_cache")]

CALLBACK = "https://app.example.com/oauth-bridge.html"


@pytest.fixture
async def connector_id() -> AsyncIterator[str]:
    require_real_pg("the real client store")
    await apply_migrations([skeleton_entry()])
    token = f"discit{uuid.uuid4().hex[:12]}"
    yield token
    await execute_store_sql("DELETE FROM connector_oauth_clients WHERE connector_id = %s", (token,))
    await release_loop_bound_resources()


@pytest.mark.parametrize("state", ["dead", "deleted"])
async def test_a_connection_whose_client_is_dead_or_deleted_is_removed(
    harness, fake: FakeOAuthServer, connector_id: str, state: str
):
    _, records, store, _, _, _ = harness
    issuer = f"{fake.base}/a"
    mcp = f"{fake.base}/mcp"
    fake.protected_mcp("/mcp", pointer=f"{fake.base}/prm")
    fake.json("/prm", {"resource": mcp, "authorization_servers": [issuer]})
    fake.authorization_server("/a", revocation_endpoint=f"{issuer}/revoke")
    fake.route("POST", "/a/revoke", Reply(status=200))
    install_in_place(make_discovered_descriptor(connector_id=connector_id, mcp_url=mcp))

    clients = ConnectorClientStore()
    row = await clients.add_dynamic(
        connector_id,
        issuer,
        RegisteredClient(
            client_id="dyn-1",
            client_secret="dyn-secret",
            auth_method="client_secret_post",
            secret_expires_at=None,
            redirect_uri=CALLBACK,
        ),
    )
    if state == "dead":
        assert await clients.mark_dead(row.client_row_id)
    else:
        assert await clients.delete_for_connector(connector_id) == 1

    records[CID] = ConnectionRecord(
        connection_id=CID,
        connector_id=connector_id,
        kind="oauth",
        way="signin",
        owner=DEPLOYMENT_PRINCIPAL,
        account_identity="a@example.com",
        enabled_sub_services=["files"],
        granted_scopes=["files.read"],
        access_token=SecretStr("old-at"),
        refresh_token=SecretStr("old-rt"),
        state="connected",
        grant=ConnectionGrant(issuer=issuer, client_id="dyn-1"),
        created_at=datetime.now(UTC),
    )
    result = await disconnect(connection_id=CID)

    assert result.upstream_revoke_outcome == "failed"
    assert fake.requests_to("/a/revoke") == []
    assert CID in store.deleted
