"""A call whose sign-in had expired, through the ``run_tool`` seam: made once more renewed, answered where it is not."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import mcp.types
import pytest
from tai42_contract.tools import RetryLevel
from tai42_kit.loop_bound import release_loop_bound_resources

import tai42_skeleton.connectors.runtime.refresh as refresh_mod
from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.structured_errors import extract_connector_error_payload
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding.registration import adapt_mcp_tool

from .._fakes.ownership_check import admit_every_use
from . import mcp_fakes
from .client_store_fake import FakeClientStore
from .conftest import installed
from .credential_path import CredentialPath, as_the_owner
from .oauth_fakes import FakeOAuthServer

pytestmark = pytest.mark.usefixtures("door_context")


@pytest.fixture(scope="module")
def mcp_server() -> Iterator[mcp_fakes.FakeMcpServer]:
    yield from mcp_fakes.serve()


@pytest.fixture
def path(
    monkeypatch: pytest.MonkeyPatch,
    mcp_server: mcp_fakes.FakeMcpServer,
    fake: FakeOAuthServer,
    client_store_fake: FakeClientStore,
) -> CredentialPath:
    """The connection, whose server takes the renewed token alone; a failing renewal backs off for no time.

    Its owner may call every tool.
    """
    monkeypatch.setattr("tai42_skeleton.authz.execution.authorize_bound_dispatch", admit_every_use)
    monkeypatch.setattr(refresh_mod, "TRANSIENT_BACKOFF_BASE_SECONDS", 0.0)
    path = CredentialPath(monkeypatch, mcp_server, fake, client_store_fake)
    mcp_server.reset(mcp_fakes.bearer_only("at-new"))
    return path


def _ping(path: CredentialPath, level: RetryLevel) -> Any:
    """The answer of the connection's owner calling the server's ``ping`` at ``level``."""

    async def run() -> Any:
        async with app.app_context(Manifest.model_validate({})):
            registry.register_connector(installed(path.descriptor))
            app._tool_binding._require_manifest().replace_mcp([path.entry])
            ping = mcp.types.Tool(name="ping", inputSchema={"type": "object", "properties": {}})
            app.tools.tool(force=True)(adapt_mcp_tool(path.entry, ping, "acme_mail_ping", 8))
            try:
                return await as_the_owner(app._tool_binding.run_tool("acme_mail_ping", {}, retry=level))
            finally:
                registry.reset_registry()
                await release_loop_bound_resources()

    return asyncio.run(run())


@pytest.mark.parametrize("level", [level for level in RetryLevel if level is not RetryLevel.NEVER], ids=str)
@pytest.mark.parametrize(
    ("refresh_token", "status", "error", "code"),
    [
        (None, 200, None, "reconnect_required"),
        ("rt-old", 400, "invalid_grant", "reconnect_required"),
        ("rt-old", 503, "temporarily_unavailable", "refresh_failing"),
    ],
    ids=["no-refresh-token", "refused", "sign-in-service-down"],
)
def test_a_call_whose_sign_in_could_not_be_renewed_is_answered_so_and_made_once(
    path: CredentialPath,
    run_rows: list[Any],
    refresh_token: str | None,
    status: int,
    error: str | None,
    code: str,
    level: RetryLevel,
) -> None:
    path.connect(refresh_token=refresh_token)
    path.token_endpoint(status=status, body={"error": error})
    payload = extract_connector_error_payload(mcp.types.CallToolResult.model_validate(_ping(path, level)))
    assert payload is not None
    assert payload["code"] == code
    assert path.attempts == ["Bearer at-old"]
    ((attempt,),) = [row.attempts for row in run_rows]
    assert (attempt["state"], attempt["retried"]) == ("never_reached", False)


def test_a_call_whose_sign_in_was_renewed_is_made_once_more(path: CredentialPath) -> None:
    path.connect()
    path.token_endpoint()
    assert _ping(path, RetryLevel.NEVER_REACHED) == {"result": "pong"}
    assert path.attempts == ["Bearer at-old", "Bearer at-new"]
