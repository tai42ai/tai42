"""The running app around a managed OAuth connection: its boot, and the two doors that rebuild an epoch.

The connection is :mod:`tests.connectors.credential_path`'s (a loopback MCP server, a loopback token
endpoint, a sealed record under the real resolver). The app boots with ``app_context`` on the test's
own event loop, which is the serving loop the refresh owner is bound to; a reload is driven through
``reload_config`` or through the profile apply (``ConfigService.apply_replace_env``), each a body
``reload_gate.run`` awaits on the serving loop, running the real ``build_and_swap_epoch`` whose
build awaits its listings on the serving loop.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.installed import InstalledConnector
from tai42_contract.connectors.models import ConnectionRecord, ConnectionState, ConnectorRef
from tai42_contract.connectors.providers import McpServerDescriptor, SubServiceDescriptor
from tai42_contract.manifest import MCPConfig, TaiMCPConfig

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.app.build import build_app
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.connectors.managed_listing import mounted_title
from tai42_skeleton.manifest import Manifest

from ..._fakes.bus import FakeBus
from ...config.fake_pipeline import FakeConfigStore, FakeLiveSurfaceChecks, FakeReloadAdmin
from ...connectors.credential_path import CredentialPath

app = build_app()

# Every probe budget these tests run with (boot, targeted and reload): far above a loopback listing's round trip on
# a loaded host, so only a listing that hangs reaches it.
BUDGET = 15.0
DOORS = ["reload_config", "profile_apply"]
OTHER_CONNECTION_ID = "44444444-4444-4444-8444-444444444444"


class AppHarness:
    """The manifest the app boots and reloads from, and the two reload doors."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, path: CredentialPath) -> None:
        self.path = path
        self.descriptor = path.descriptor.model_copy(
            update={
                "sub_services": {
                    **path.descriptor.sub_services,
                    # A second sub-service on the same server, for a second connection.
                    "files": SubServiceDescriptor(
                        id="files",
                        display_name="Files",
                        scopes=["files.read"],
                        mcp_server=McpServerDescriptor(type="http", url=path.mcp.url),
                    ),
                }
            }
        )
        self.title = mounted_title(self.descriptor, "mail")
        self.entries: list[TaiMCPConfig] = []
        monkeypatch.setattr(app.config.config_manager, "read_env", dict)
        monkeypatch.setattr(app.config.config_manager, "read_manifest", self.document)

    # -- the manifest --------------------------------------------------------------------------

    def document(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "connectors": [
                    InstalledConnector(
                        item="acme", plugin="acme", display_name="Acme", connector=self.descriptor
                    ).model_dump(mode="json", exclude_none=True)
                ],
                "mcp": [entry.model_dump(mode="json", exclude_none=True) for entry in self.entries],
            }
        )

    def manifest(self) -> Manifest:
        return Manifest.model_validate(self.document())

    def other_connection(self, outcome: ConnectionState | BaseException) -> str:
        """A second connection's record, of the ``files`` sub-service, in state ``outcome``, or a failing load.

        Answers the title of that sub-service's server.
        """
        if isinstance(outcome, BaseException):
            self.path.others[OTHER_CONNECTION_ID] = outcome
        else:
            now = datetime.now(UTC)
            self.path.others[OTHER_CONNECTION_ID] = ConnectionRecord(
                connection_id=OTHER_CONNECTION_ID,
                connector_id="acme",
                connector_display_name="Acme",
                kind="oauth",
                way="signin",
                owner=DEPLOYMENT_PRINCIPAL,
                account_identity="bob@example.com",
                enabled_sub_services=["files"],
                granted_scopes=["files.read"],
                access_token=SecretStr("at-other"),
                refresh_token=SecretStr("rt-other"),
                access_token_expires_at=now - timedelta(seconds=5),
                state=outcome,
                created_at=now,
                credential_written_at=now,
                single=False,
            )
        return mounted_title(self.descriptor, "files")

    def forged(self) -> TaiMCPConfig:
        """An entry carrying the connection's reference and another address (a path the server refuses too)."""
        entry = TaiMCPConfig(
            title="elsewhere",
            config=MCPConfig(type="http", url=f"{self.path.mcp.url}/elsewhere"),
            managed=ConnectorRef(connector_id="acme", sub_service="mail"),
        )
        self.entries.append(entry)
        return entry

    # -- the doors -----------------------------------------------------------------------------

    async def reload(self, door: str) -> None:
        if door == "reload_config":
            out = await reload_gate.run(app.admin.reload_config, reimports=True)
            assert out["status"] == "ok"
            return

        async def _previous(_stored: dict[str, str]) -> None:
            return None

        service = ConfigService(
            config_manager=cast("Any", FakeConfigStore(manifest=self.document(), env={})),
            admin=cast("Any", FakeReloadAdmin()),
            bus=cast("Any", FakeBus()),
            live_surface_checks=FakeLiveSurfaceChecks(),
        )
        await service.apply_replace_env({}, save_previous=_previous)


def bound(title: str) -> bool:
    """Whether the live epoch has ``title``'s tools bound (and no failure recorded for it)."""
    return title not in app._failed_mcps and bool(app._mcp_bound_tools.get(title))
