"""Descriptor-only (package-less) install/uninstall/update over faked seams.

A descriptor-only plugin (``spec.package is None`` — an all-``mcp-server`` listing) installs
NOTHING but its manifest entries: no pip runs, no migrations, no package removal. This pins:

* the pip runner is NEVER called for a descriptor spec on install / uninstall / update;
* an item shipping a connector lands its installed-connector entry and its managed entries, and asks no env;
* the attribution row carries ``source='spec'`` + artifact_ref + sha256;
* a ``spec`` source is accepted only with the full github-style pointer;
* a delivery-form change between versions (descriptor <-> package) is refused;
* an attribution failure unwinds the manifest entries this install wrote;
* the uninstall is refused while a connection of the shipped connector is in use, and forgets its vendor app and
  kept listings after every step that can refuse and before it drops the item, so a refused uninstall forgets
  nothing and a failed forget leaves the item for a re-run to finish.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.connectors.store.persistence import ServedRecord
from tai42_skeleton.marketplace import connector_rules
from tai42_skeleton.marketplace.errors import ConnectorInUseError, InstallStateError, RegistryResponseError
from tai42_skeleton.marketplace.installer import Installer
from tai42_skeleton.marketplace.manifest_patch import apply_provides

from ._specs import connector_item, make_resolved, make_spec
from .test_installer_mcp_env import Harness, _FakeFleetLock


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
    """The manifest an earlier install of ``spec`` left: its installed-connector entry and its managed entries."""
    manifest: dict[str, Any] = {}
    apply_provides(manifest, spec)
    return manifest


class _VendorApps:
    """The stored-client store as the uninstall reaches it: records the connectors whose vendor app it forgot."""

    def __init__(self) -> None:
        self.forgotten: list[str] = []

    async def delete_for_connector(self, connector_id: str) -> int:
        self.forgotten.append(connector_id)
        return 1


def _installer(h: Harness) -> Installer:
    return Installer(
        registry=h.registry,  # type: ignore[arg-type]
        pip_runner=h.pip,  # type: ignore[arg-type]
        store=h.store,  # type: ignore[arg-type]
        config_service=h.svc,  # type: ignore[arg-type]
        fleet_lock=_FakeFleetLock(),
        config_manager=h.cm,  # type: ignore[arg-type]
    )


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The connection records the uninstall's in-use check reads; empty unless a test adds one."""
    records: list[Any] = []

    async def _load_all_records() -> list[ServedRecord]:
        return [ServedRecord(record=record, single=True) for record in records]

    monkeypatch.setattr(connector_rules, "load_all_records", _load_all_records)
    return records


@pytest.fixture
def vendor_apps(monkeypatch: pytest.MonkeyPatch) -> _VendorApps:
    store = _VendorApps()
    monkeypatch.setattr(connector_rules.client_store, "active_client_store", lambda: store)
    return store


@pytest.fixture
def forgotten_listings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The managed entries whose kept listing the uninstall deleted, in order."""
    titles: list[str] = []

    async def _forget(forgotten: list[str]) -> int:
        titles.extend(forgotten)
        return len(forgotten)

    monkeypatch.setattr(connector_rules, "forget_kept_listings", _forget)
    return titles


async def test_descriptor_install_never_pips_and_lands_the_connector_and_its_managed_entry() -> None:
    spec = _connector_spec()
    h, pip = _descriptor_harness()
    h.registry.resolved = _spec_resolved(spec)
    result = await _installer(h).install(spec.ref)
    assert pip.calls == []  # no pip for a descriptor spec
    assert [c["connector"]["id"] for c in h.cm._manifest["connectors"]] == ["acme"]
    assert [e["title"] for e in h.cm._manifest["mcp"]] == ["acme_main"]
    assert h.cm._env == {}  # a connector asks no install-time env
    # The receipt reports a descriptor delivery and no pip output.
    assert result["pip_output"] is None
    assert result["package"] is None
    # The attribution row carries the spec source + pointer.
    row = h.store.rows[spec.ref]
    assert row.source == "spec"
    assert row.artifact_ref == "https://raw.githubusercontent.com/tai42ai/acme-connector/v1/tai-plugin.yml"
    assert row.sha256 == "a" * 64


async def test_descriptor_uninstall_never_pips_drops_the_entries_and_forgets_the_vendor_app(
    connections: list[Any], vendor_apps: _VendorApps, forgotten_listings: list[str]
) -> None:
    spec = _connector_spec()
    h, pip = _descriptor_harness()
    h.cm._manifest = _installed_manifest(spec)
    h.store.preload(spec)
    connections.append(SimpleNamespace(connector_id="acme", state="revoked"))
    result = await _installer(h).uninstall(spec.ref)
    assert pip.calls == []
    assert result["uninstalled"] is True
    assert h.cm._manifest["connectors"] == []
    assert h.cm._manifest["mcp"] == []
    assert spec.ref not in h.store.rows
    assert vendor_apps.forgotten == ["acme"]
    # The kept listing of each managed entry the item wrote goes with the entries.
    assert forgotten_listings == [entry["title"] for entry in _installed_manifest(spec)["mcp"]]


async def test_a_failed_forget_leaves_the_item_installed_and_a_re_run_finishes_the_uninstall(
    connections: list[Any], vendor_apps: _VendorApps, forgotten_listings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _connector_spec()
    h, _pip = _descriptor_harness()
    h.cm._manifest = _installed_manifest(spec)
    h.store.preload(spec)

    class _StoreDownError(RuntimeError):
        pass

    async def _failing(_connector_id: str) -> int:
        raise _StoreDownError("the client store is down")

    with monkeypatch.context() as down:
        down.setattr(vendor_apps, "delete_for_connector", _failing)
        with pytest.raises(_StoreDownError):
            await _installer(h).uninstall(spec.ref)
    # The item is still installed, so the uninstall can run again and reach its vendor app.
    assert spec.ref in h.store.rows
    result = await _installer(h).uninstall(spec.ref)
    assert result["uninstalled"] is True
    assert spec.ref not in h.store.rows
    assert vendor_apps.forgotten == ["acme"]
    assert forgotten_listings == [entry["title"] for entry in _installed_manifest(spec)["mcp"]]


async def test_an_uninstall_refused_while_its_environment_is_built_forgets_nothing(
    connections: list[Any], vendor_apps: _VendorApps, forgotten_listings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = make_spec(
        namespace="tai42",
        name="acme-connector",
        package="tai42-acme-connector",
        contract=None,
        provides=[connector_item("acme")],
    )
    h, _pip = _descriptor_harness()
    h.cm._manifest = _installed_manifest(spec)
    h.store.preload(spec)

    async def _refusing(self: Installer, ref: str, *_args: Any, subject: str) -> Any:
        raise InstallStateError(subject)

    monkeypatch.setattr(Installer, "_prepare_environment", _refusing)
    with pytest.raises(InstallStateError, match="cannot uninstall"):
        await _installer(h).uninstall(spec.ref)
    # The item stays installed with its connector's vendor app and its kept listings.
    assert spec.ref in h.store.rows
    assert vendor_apps.forgotten == []
    assert forgotten_listings == []


@pytest.mark.parametrize("state", ["connected", "expired"])
async def test_descriptor_uninstall_is_refused_while_a_connection_is_in_use(
    connections: list[Any], vendor_apps: _VendorApps, forgotten_listings: list[str], state: str
) -> None:
    spec = _connector_spec()
    h, pip = _descriptor_harness()
    h.cm._manifest = _installed_manifest(spec)
    h.store.preload(spec)
    connections.append(SimpleNamespace(connector_id="acme", state=state))
    with pytest.raises(ConnectorInUseError, match="connector acme has 1 connection"):
        await _installer(h).uninstall(spec.ref)
    # Nothing changed: the entries, the row and the vendor app stay.
    assert [c["connector"]["id"] for c in h.cm._manifest["connectors"]] == ["acme"]
    assert spec.ref in h.store.rows
    assert vendor_apps.forgotten == []
    assert forgotten_listings == []
    assert pip.calls == []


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
    # Attribution-FAILURE path: the manifest persist SUCCEEDS (the connector is added), then a
    # LATER step — the store.record attribution write — fails. The installer unwind must REVERSE
    # the provides patch, so the connector is genuinely added-THEN-removed (not never-added).
    spec = _connector_spec()
    h, pip = _descriptor_harness()
    h.registry.resolved = _spec_resolved(spec)

    captured: dict = {}

    async def _failing_record(*args: object, **kwargs: object) -> None:
        # Runs AFTER the manifest persist committed: snapshot the just-added connector, then
        # fail the attribution write to drive the manifest reversal.
        captured["connectors"] = [c["connector"]["id"] for c in h.cm._manifest.get("connectors", [])]
        raise RuntimeError("attribution store down")

    h.store.record = _failing_record  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="attribution store down"):
        await _installer(h).install(spec.ref)

    # The connector WAS added before the attribution step ran...
    assert captured["connectors"] == ["acme"]
    # ...and the unwind reversed the provides patch, dropping the just-added entries; no row remains.
    assert pip.calls == []
    assert h.cm._manifest.get("connectors", []) == []
    assert h.cm._manifest.get("mcp", []) == []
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
