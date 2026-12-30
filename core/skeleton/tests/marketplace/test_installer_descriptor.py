"""Descriptor-only (package-less) install/uninstall/update over faked seams.

A descriptor-only plugin (``spec.package is None`` — an all-``mcp-server`` listing) installs
NOTHING but its manifest entries: no pip runs, no migrations, no package removal. This pins:

* the pip runner is NEVER called for a descriptor spec on install / uninstall / update;
* an item shipping a connector lands its installed-connector entry alone, and asks no env;
* the attribution row carries ``source='spec'`` + artifact_ref + sha256;
* a ``spec`` source is accepted only with the full github-style pointer;
* a delivery-form change between versions (descriptor <-> package) is refused;
* an attribution failure unwinds the manifest entries this install wrote;
* the uninstall ends the shipped connector once the manifest is written and before it drops the item, so a refused
  uninstall ends nothing and a failed end leaves the item for a re-run to finish: its connections are revoked, and
  its clients, settings, kept listings and overlay rows deleted.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.plugins import PluginSpec
from tai42_kit.clients.background_end import wait_for_background_ends
from tai42_kit.time_testing import park_until

from tai42_skeleton.connectors.service.connection_service import letting_go
from tai42_skeleton.marketplace.errors import InstallStateError, RegistryResponseError
from tai42_skeleton.marketplace.installer import Installer
from tai42_skeleton.marketplace.manifest_patch import apply_provides

from ..connectors.conftest import CID, CID2
from ._connector_stores import ConnectorStores
from ._installer_env_fakes import FakeFleetLock, Harness
from ._installer_fakes import no_name_held
from ._specs import connector_item, make_resolved, make_spec


class _NeverPip:
    """A pip runner that fails loudly if invoked — a descriptor install must never pip."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        raise AssertionError(f"pip must not run for a descriptor-only spec, got: {args}")


def _connector_spec(*, version: str = "1.0.0", discovered: bool = False) -> PluginSpec:
    return make_spec(
        namespace="tai42",
        name="acme-connector",
        package=None,
        contract=None,
        version=version,
        provides=[connector_item("acme", discovered=discovered)],
    )


def _spec_resolved(spec, *, version: str | None = None, **overrides):
    defaults: dict = {
        "source": "spec",
        "repository_url": "https://github.com/tai42ai/acme-connector",
        "tag": f"v{version or spec.version}",
        "artifact_ref": "https://raw.githubusercontent.com/tai42ai/acme-connector/v1/tai-plugin.yml",
        "sha256": "a" * 64,
    }
    defaults.update(overrides)
    return make_resolved(spec, version=version, **defaults)


def _descriptor_harness() -> tuple[Harness, _NeverPip]:
    h = Harness()
    pip = _NeverPip()
    h.pip = pip  # type: ignore[assignment]
    return h, pip


def _installed_manifest(spec: PluginSpec) -> dict[str, Any]:
    """The manifest an earlier install of ``spec`` left: its installed-connector entry."""
    manifest: dict[str, Any] = {}
    apply_provides(manifest, spec)
    return manifest


def _installer(h: Harness) -> Installer:
    return Installer(
        registry=h.registry,  # type: ignore[arg-type]
        pip_runner=h.pip,  # type: ignore[arg-type]
        store=h.store,  # type: ignore[arg-type]
        config_service=h.svc,  # type: ignore[arg-type]
        fleet_lock=FakeFleetLock(),
        config_manager=h.cm,  # type: ignore[arg-type]
        name_holders=no_name_held,
    )


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> ConnectorStores:
    return ConnectorStores(monkeypatch)


def _installed(spec: PluginSpec) -> Harness:
    """A deployment ``spec`` is installed in."""
    h, _pip = _descriptor_harness()
    h.cm._manifest = _installed_manifest(spec)
    h.store.preload(spec)
    return h


def _ended(count: int) -> list[dict[str, Any]]:
    """The receipt's row of the connector ``acme``."""
    noun = {"one": "connection", "many": "connections"}
    return [{"connector_id": "acme", "display_name": "acme", "noun": noun, "revoked_connections": count}]


async def test_descriptor_install_never_pips_and_lands_the_connector_alone() -> None:
    spec = _connector_spec()
    h, pip = _descriptor_harness()
    h.registry.resolved = _spec_resolved(spec)
    result = await _installer(h).install(spec.ref)
    assert pip.calls == []  # no pip for a descriptor spec
    assert [c["connector"]["id"] for c in h.cm._manifest["connectors"]] == ["acme"]
    assert "mcp" not in h.cm._manifest  # its servers are mounted from the connector
    assert result["notes"] == []
    assert h.cm._env == {}  # a connector asks no install-time env
    # The receipt reports a descriptor delivery and no pip output.
    assert result["pip_output"] is None
    assert result["package"] is None
    # The attribution row carries the spec source + pointer.
    row = h.store.rows[spec.ref]
    assert row.source == "spec"
    assert row.artifact_ref == "https://raw.githubusercontent.com/tai42ai/acme-connector/v1/tai-plugin.yml"
    assert row.sha256 == "a" * 64


async def test_descriptor_uninstall_never_pips_and_ends_the_connector(stores: ConnectorStores) -> None:
    spec = _connector_spec()
    h, pip = _descriptor_harness()
    h.cm._manifest = _installed_manifest(spec)
    h.store.preload(spec)
    stores.connect(CID)
    stores.connect(CID2, owner="user:bob", state="expired")
    stores.add_client("acme")
    stores.add_client("other")
    result = await _installer(h).uninstall(spec.ref)
    assert pip.calls == []
    assert result["uninstalled"] is True
    assert result["notes"] == []
    assert result["connectors_ended"] == _ended(2)
    assert h.cm._manifest == {"connectors": []}
    assert spec.ref not in h.store.rows
    for connection_id in (CID, CID2):
        ended = stores.connection(connection_id)
        assert (ended.state, ended.state_text) == ("revoked", "acme does not exist (deleted)")
    assert [client.connector_id for client in stores.clients.rows] == ["other"]


async def test_an_ended_connector_is_named_as_its_plugin_is_shown(stores: ConnectorStores) -> None:
    spec = _connector_spec().model_copy(update={"display_name": "Acme"})
    stores.connect(CID)
    result = await _installer(_installed(spec)).uninstall(spec.ref)
    assert [row["display_name"] for row in result["connectors_ended"]] == ["Acme"]
    assert stores.connection(CID).state_text == "Acme does not exist (deleted)"


async def test_a_plugin_that_ships_no_connector_ends_none() -> None:
    h = Harness()
    spec = make_spec(provides=[{"kind": "tool", "name": "gen-uuid", "module": "pkg.tools.uuid", "description": "d"}])
    h.store.preload(spec)
    assert (await h.installer().uninstall(spec.ref))["connectors_ended"] == []


async def test_an_uninstall_answers_before_the_vendor_does_and_lets_go_by_what_it_removed(
    stores: ConnectorStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _connector_spec()
    stores.connect(CID)
    stores.add_client("acme")
    answering = asyncio.Event()

    async def slow_revoke(*args: Any) -> Any:
        await park_until(answering)
        return await stores.vendor_revokes(*args)

    monkeypatch.setattr(letting_go, "revoke_grant", slow_revoke)
    await _installer(_installed(spec)).uninstall(spec.ref)
    assert stores.connection(CID).vendor_revocation is None
    assert stores.clients.rows == []

    answering.set()
    await wait_for_background_ends()
    assert stores.connection(CID).vendor_revocation == "revoked"
    ((connection_id, means),) = stores.let_go
    assert connection_id == CID
    assert means is not None
    assert means.descriptor == spec.provides[0].connector
    assert [client.client_id for client in means.clients or []] == ["client"]


async def test_an_uninstall_that_waits_for_the_vendors_returns_with_their_answers(stores: ConnectorStores) -> None:
    spec = _connector_spec()
    stores.connect(CID)
    await _installer(_installed(spec)).uninstall(spec.ref, wait_for_vendors=True)
    assert stores.connection(CID).vendor_revocation == "revoked"


async def test_an_uninstall_removes_what_each_of_a_connectors_servers_left(stores: ConnectorStores) -> None:
    item = connector_item("acme")
    sub_services = item["connector"]["sub_services"]
    sub_services["files"] = {**sub_services["main"], "id": "files", "display_name": "Files"}
    spec = make_spec(namespace="tai42", name="acme-connector", package=None, contract=None, provides=[item])
    stores.list_tools("acme_main", "send")
    stores.list_tools("acme_files", "read")
    stores.list_tools("other", "send")
    stores.extend("acme", "main", {"send": [["retry", "trace"]]})
    stores.extend("other", "main", {})
    stores.overlays = {
        "acme_main__send",
        "acme_main__send_retry",
        "acme_main__send_retry_trace",
        "acme_files__read",
        "other__send",
    }
    await _installer(_installed(spec)).uninstall(spec.ref)
    assert list(stores.kept) == ["other"]
    assert [row.connector_id for row in stores.settings] == ["other"]
    assert stores.overlays == {"other__send"}


async def test_a_failed_end_leaves_the_item_installed_and_a_re_run_finishes_the_uninstall(
    stores: ConnectorStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _connector_spec()
    h = _installed(spec)
    stores.connect(CID)
    stores.add_client("acme")
    stores.list_tools("acme", "send")

    class _StoreDownError(RuntimeError):
        pass

    async def _failing(_connector_id: str) -> int:
        raise _StoreDownError("the client store is down")

    with monkeypatch.context() as down:
        down.setattr(stores.clients, "delete_for_connector", _failing)
        with pytest.raises(_StoreDownError):
            await _installer(h).uninstall(spec.ref)
    # The item is still installed, so the uninstall can run again and reach what is left of its connector.
    assert spec.ref in h.store.rows
    assert stores.connection(CID).state == "revoked"
    result = await _installer(h).uninstall(spec.ref)
    assert result["uninstalled"] is True
    assert result["connectors_ended"] == _ended(0)
    assert spec.ref not in h.store.rows
    assert stores.clients.rows == []
    assert stores.kept == {}


async def test_an_uninstall_refused_while_its_environment_is_built_ends_nothing(
    stores: ConnectorStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = make_spec(
        namespace="tai42",
        name="acme-connector",
        package="tai42-acme-connector",
        contract=None,
        provides=[connector_item("acme")],
    )
    h = _installed(spec)
    stores.connect(CID)
    stores.add_client("acme")

    async def _refusing(self: Installer, ref: str, *_args: Any, subject: str) -> Any:
        raise InstallStateError(subject)

    monkeypatch.setattr(Installer, "_prepare_environment", _refusing)
    with pytest.raises(InstallStateError, match="cannot uninstall"):
        await _installer(h).uninstall(spec.ref)
    assert spec.ref in h.store.rows
    assert stores.connection(CID).state == "connected"
    assert len(stores.clients.rows) == 1


async def test_an_uninstall_whose_manifest_write_fails_ends_nothing(
    stores: ConnectorStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _connector_spec()
    h = _installed(spec)
    stores.connect(CID)

    async def _failing(_mutator: Any) -> Any:
        raise RuntimeError("manifest persist failed")

    monkeypatch.setattr(h.svc, "persist_change", _failing)
    with pytest.raises(RuntimeError, match="manifest persist failed"):
        await _installer(h).uninstall(spec.ref)
    assert spec.ref in h.store.rows
    assert stores.connection(CID).state == "connected"


async def test_descriptor_update_never_pips() -> None:
    old = _connector_spec(version="1.0.0")
    new = _connector_spec(version="2.0.0")
    h, pip = _descriptor_harness()
    h.cm._manifest = _installed_manifest(old)
    h.store.preload(old)
    h.registry.resolved = _spec_resolved(new, version="2.0.0")
    result = await _installer(h).update(old.ref)
    assert pip.calls == []
    assert result["package"] is None
    assert h.store.rows[old.ref].version == "2.0.0"


async def test_spec_source_rejected_without_full_pointer() -> None:
    spec = _connector_spec()
    h, _pip = _descriptor_harness()
    # A spec source missing its repository_url/tag pointer is garbled registry data (502).
    h.registry.resolved = _spec_resolved(spec, repository_url=None, tag=None)
    with pytest.raises(RegistryResponseError, match="repository_url or tag"):
        await _installer(h).install(spec.ref)


async def test_delivery_form_change_between_versions_is_refused() -> None:
    # Installed as a descriptor; the new version ships a package (a packaged connector).
    old = _connector_spec(version="1.0.0")
    new = make_spec(
        namespace="tai42",
        name="acme-connector",
        package="tai42-acme-connector",
        version="2.0.0",
        contract=None,
        provides=[connector_item("acme")],
    )
    h, pip = _descriptor_harness()
    h.store.preload(old)
    h.registry.resolved = make_resolved(new, version="2.0.0", source="github", repository_url="https://x", tag="v2.0.0")
    with pytest.raises(InstallStateError, match="delivery form changed between versions"):
        await _installer(h).update(old.ref)
    assert pip.calls == []
    assert h.store.rows[old.ref].version == "1.0.0"


async def test_descriptor_install_attribution_failure_reverses_the_manifest_patch() -> None:
    # Reload-FAILURE path: the attribution row is written and the manifest persist SUCCEEDS (the
    # connector is added), then the reload fails. The installer unwind must REVERSE both, so the
    # connector is genuinely added-THEN-removed (not never-added).
    from tai42_skeleton.operations._broadcast import FleetBroadcastError

    spec = _connector_spec()
    h, pip = _descriptor_harness()
    h.registry.resolved = _spec_resolved(spec)

    captured: dict = {}

    converge = h.svc.converge

    async def _failing_reload(persisted: Any) -> Any:
        # Runs AFTER the manifest persist committed: snapshot the just-added connector and the
        # row, then fail this one reload to drive the reversal.
        h.svc.converge = converge  # type: ignore[method-assign]
        captured["connectors"] = [c["connector"]["id"] for c in h.cm._manifest.get("connectors", [])]
        captured["rows"] = list(h.store.rows)
        result = await converge(persisted)
        raise FleetBroadcastError("reload_config", result.fleet, RuntimeError("reload failed"))

    h.svc.converge = _failing_reload  # type: ignore[method-assign]

    with pytest.raises(FleetBroadcastError, match="reload failed"):
        await _installer(h).install(spec.ref)

    # The connector and its row WERE written before the reload ran...
    assert captured == {"connectors": ["acme"], "rows": [spec.ref]}
    # ...and the unwind reversed the provides patch, dropping the just-added entry; no row remains.
    assert pip.calls == []
    assert h.cm._manifest.get("connectors", []) == []
    assert h.store.rows == {}


@pytest.mark.parametrize("discovered", [False, True], ids=["declared sign-in", "discovered sign-in"])
async def test_descriptor_install_preview_reports_the_delivery_and_no_required_env(discovered: bool) -> None:
    spec = _connector_spec(discovered=discovered)
    h, _pip = _descriptor_harness()
    h.registry.resolved = _spec_resolved(spec)
    preview = await _installer(h).preview(spec.ref)
    assert preview["delivery"] == "descriptor"
    assert preview["required_env"] == []
    assert preview["missing_env"] == []
