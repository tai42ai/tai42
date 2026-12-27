"""The install flow: happy step order, pre-flight refusals, and the unwind matrix."""

from __future__ import annotations

import importlib.metadata
from typing import Any

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.app.boot_rules import BackendNeedsBusError
from tai42_skeleton.marketplace.environments import build as build_module
from tai42_skeleton.marketplace.environments.change import OperationChange
from tai42_skeleton.marketplace.environments.settings import PLUGINS_DIR_UNSET
from tai42_skeleton.marketplace.errors import (
    ArtifactIntegrityError,
    ContractIncompatibleError,
    InstallStateError,
    InstallUnwindError,
    MalformedRefError,
    ManifestCollisionError,
    ManifestComposeError,
    PipFailedError,
    PluginsDirError,
    RegistryResponseError,
    SkillPathEmptyError,
    VersionRefusedError,
)
from tai42_skeleton.operations import NotSupportedError
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.storage import ownership as ownership_module
from tai42_skeleton.template import NoStorageProviderError

from ._installer_fakes import (
    GH_ARTIFACT,
    Harness,
    another_door_writes_during_the_row_record,
    assert_no_pip,
    fake_verified_fetch,
    image_without_the_plugin,
    layer_inputs,
    server_inputs,
)
from ._skill_files_world import (
    INSTALLED_SKILL_RECORD,
    NOTES_FILES,
    SKILL_FOLDER,
    SkillWorld,
    skill_spec,
    skill_world,
    version_folder,
)
from ._specs import make_resolved, make_spec, mcp_server_item, skill_item

# -- install: happy ----------------------------------------------------------


async def test_install_happy_step_order_manifest_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    spec = make_spec(provides=[{"kind": "tool", "name": "gen-uuid", "module": "pkg.tools.uuid", "description": "d"}])
    h.registry.resolved = make_resolved(spec, version="1.0.0")

    result = await h.installer().install("tai42/toolbox")  # no version -> resolved pin

    # Fleet lock wraps the whole operation; resolve/pip/write/reload/record order.
    assert h.events[0] == "lock:acquire"
    assert h.events[-1] == "lock:release"
    order = [e for e in h.events if e in ("registry:resolve", "pip", "cm:write", "reload", "store:record")]
    assert order == ["registry:resolve", "pip", "cm:write", "reload", "store:record"]
    # The persisted manifest carries the patched tool entry.
    assert h.svc.writes[-1]["tools"] == [{"title": "pkg.tools.uuid", "module": "pkg.tools.uuid"}]
    # The response reports the RESOLVED version even though the caller passed None.
    assert result["version"] == "1.0.0"
    assert result["package"] == "tai42-toolbox"
    # The reload field hands up the change's structured outcome (the op renders it): the
    # local reload result plus the fleet fan-out (single-worker harness => the local-only note).
    assert result["reload"].local["reloaded"] is True
    assert result["reload"].fanout == {
        "mode": "local-only",
        "note": "no worker bus configured; only this worker reloaded",
    }


async def test_a_packaged_install_without_a_plugins_directory_refuses_before_any_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.plugins_dir = None
    h.registry.resolved = make_resolved(make_spec())

    with pytest.raises(PluginsDirError) as caught:
        await h.installer().install("tai42/toolbox")

    assert str(caught.value) == PLUGINS_DIR_UNSET
    assert_no_pip(h)
    assert h.svc.writes == []
    assert h.store.record_calls == []


async def test_a_descriptor_install_needs_no_plugins_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.plugins_dir = None
    spec = make_spec(package=None, provides=[mcp_server_item()], contract=None)
    h.registry.resolved = make_resolved(spec, contract_range=None)

    result = await h.installer().install("tai42/toolbox")

    assert result["version"] == "1.0.0"
    assert_no_pip(h)
    assert h.store.record_calls != []


async def test_installing_a_server_package_builds_its_own_environment_and_leaves_the_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    spec = make_spec(provides=[mcp_server_item()], contract=None)
    h.registry.resolved = make_resolved(spec, contract_range=None)

    await h.installer().install("tai42/toolbox")

    assert server_inputs(h, "tai42-toolbox") == ["tai42/toolbox 1.0.0"]
    assert layer_inputs(h) is None
    (call,) = h.pip.calls
    assert call[0] == "--python"
    assert call[-1] == "tai42-toolbox==1.0.0"


async def test_install_config_item_contributes_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    spec = make_spec(provides=[{"kind": "config", "name": "vault", "module": "pkg.config.vault", "description": "d"}])
    h.registry.resolved = make_resolved(spec)
    result = await h.installer().install("tai42/toolbox")
    assert any("TAI_CONFIG_MODE" in note for note in result["notes"])


async def test_install_version_pinning_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    spec = make_spec(version="1.2.3")
    h.registry.resolved = make_resolved(spec, version="1.2.3")
    await h.installer().install("tai42/toolbox", "1.2.3")
    assert h.registry.resolve_calls == [("tai42", "toolbox", "1.2.3")]
    assert h.pip.calls[0][-1] == "tai42-toolbox==1.2.3"


async def test_install_github_fetches_verifies_and_installs_local_tarball(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    calls = fake_verified_fetch(monkeypatch)
    h = Harness()
    spec = make_spec(version="2.0.0")
    h.registry.resolved = make_resolved(
        spec,
        source="github",
        version="2.0.0",
        repository_url="https://github.com/tai42ai/toolbox",
        tag="v2.0.0",
        artifact_ref=GH_ARTIFACT,
        sha256="a" * 64,
    )
    await h.installer().install("tai42/toolbox")

    # The verified fetch was driven with the registry artifact_ref + sha256.
    assert calls[0]["artifact_ref"] == GH_ARTIFACT
    assert calls[0]["sha256"] == "a" * 64
    # pip installed the verified archive, kept under the plugins directory by its content
    # hash, never a git+url clone.
    assert h.plugins_dir is not None
    archive = h.plugins_dir / "artifacts" / f"{'a' * 64}.tar.gz"
    assert h.pip.calls[0][-1] == str(archive)
    assert archive.read_bytes() == b"verified archive"
    # The attribution row keeps the github provenance AND the verified pin, so a
    # later update-unwind can re-fetch and re-verify the old artifact.
    row = h.store.record_calls[-1]
    assert row[3:7] == ("https://github.com/tai42ai/toolbox", "v2.0.0", GH_ARTIFACT, "a" * 64)


async def test_install_github_integrity_mismatch_never_calls_pip(monkeypatch: pytest.MonkeyPatch) -> None:
    # A sha256 mismatch during the verified fetch aborts the install: no pip, no
    # manifest write, no attribution — and no git fallback.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")

    async def mismatch(package, version, artifact_ref, sha256, dest_dir):
        raise ArtifactIntegrityError(expected_sha256="a" * 64, actual_sha256="b" * 64, artifact_ref=artifact_ref)

    image_without_the_plugin(monkeypatch)
    monkeypatch.setattr(build_module, "fetch_verified_artifact", mismatch)
    h = Harness()
    spec = make_spec(version="2.0.0")
    h.registry.resolved = make_resolved(
        spec, source="github", version="2.0.0", repository_url="https://github.com/tai42ai/toolbox", tag="v2.0.0"
    )
    with pytest.raises(ArtifactIntegrityError):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)
    assert h.svc.writes == []
    assert h.store.record_calls == []


async def test_install_github_fetch_failure_never_calls_pip(monkeypatch: pytest.MonkeyPatch) -> None:
    # A download failure likewise aborts with no pip and no git fallback.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")

    async def boom(package, version, artifact_ref, sha256, dest_dir):
        raise RuntimeError("network down")

    image_without_the_plugin(monkeypatch)
    monkeypatch.setattr(build_module, "fetch_verified_artifact", boom)
    h = Harness()
    spec = make_spec(version="2.0.0")
    h.registry.resolved = make_resolved(
        spec, source="github", version="2.0.0", repository_url="https://github.com/tai42ai/toolbox", tag="v2.0.0"
    )
    with pytest.raises(RuntimeError, match="network down"):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)


# -- install: pre-flight refusals (pip never called) -------------------------


async def test_install_already_installed_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness()
    spec = make_spec()
    h.store.preload(spec, version="1.0.0")
    with pytest.raises(InstallStateError, match="already installed"):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)


async def test_install_no_published_version_maps_to_not_found() -> None:
    from tai42_skeleton.marketplace.errors import ListingNotFoundError

    h = Harness()
    h.registry.resolve_error = ListingNotFoundError("marketplace listing not found: tai42/toolbox")
    with pytest.raises(ListingNotFoundError):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)


async def test_install_killed_version_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness()
    h.registry.resolve_error = VersionRefusedError("version is killed")
    with pytest.raises(VersionRefusedError):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)


async def test_install_critical_advisory_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    spec = make_spec()
    h.registry.resolved = make_resolved(
        spec, advisories=[{"severity": "critical", "withdrawn_at": None, "summary": "RCE"}]
    )
    with pytest.raises(VersionRefusedError, match="critical advisory"):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)


async def test_install_noncritical_advisory_installs_and_rides_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    spec = make_spec()
    adv = [{"severity": "medium", "withdrawn_at": None, "summary": "minor"}]
    h.registry.resolved = make_resolved(spec, advisories=adv)
    result = await h.installer().install("tai42/toolbox")
    assert h.pip.calls  # installed
    assert result["advisories"] == adv


async def test_install_invalid_spec_is_registry_response_error(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness()
    spec = make_spec()
    resolved = make_resolved(spec)
    resolved["spec"] = {"not": "a valid spec"}
    h.registry.resolved = resolved
    with pytest.raises(RegistryResponseError, match="invalid plugin spec"):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)


async def test_install_contract_incompatible_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "2.0.0")
    h = Harness()
    spec = make_spec()
    h.registry.resolved = make_resolved(spec, contract_range=">=0.1,<1.0")
    with pytest.raises(ContractIncompatibleError) as exc:
        await h.installer().install("tai42/toolbox")
    assert ">=0.1,<1.0" in str(exc.value)
    assert "2.0.0" in str(exc.value)
    assert_no_pip(h)


async def test_install_dev_versioned_contract_inside_range_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    # A dev/pre-release installed contract inside the range must NOT be refused
    # (the SpecifierSet is evaluated with prereleases=True).
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.5.0.dev3")
    h = Harness()
    spec = make_spec()
    h.registry.resolved = make_resolved(spec, contract_range=">=0.1,<1.0")
    await h.installer().install("tai42/toolbox")
    assert h.pip.calls  # proceeded to install


async def test_install_manifest_collision_preflight_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness(manifest={"tools": [{"title": "x", "module": "pkg.tools.uuid"}]})
    spec = make_spec(provides=[{"kind": "tool", "name": "gen-uuid", "module": "pkg.tools.uuid", "description": "d"}])
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(ManifestCollisionError):
        await h.installer().install("tai42/toolbox")
    assert_no_pip(h)


async def test_install_bad_ref_raises_malformed_ref_error() -> None:
    h = Harness()
    # A malformed ref is a typed MalformedRefError (mapped to a 400 at the
    # boundary), distinct from a server-side invariant fault.
    with pytest.raises(MalformedRefError, match="namespace/name"):
        await h.installer().install("noslash")


# -- install: unwind matrix --------------------------------------------------


async def test_install_pip_failure_leaves_manifest_and_store_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.pip.fail_on = {0}
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(PipFailedError):
        await h.installer().install("tai42/toolbox")
    assert h.svc.writes == []
    assert h.store.record_calls == []


async def test_install_manifest_persist_failure_swaps_the_layer_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    # The manifest persist fails BEFORE the change lands (nothing persisted), so the
    # pipeline aborts and the installer needs no manifest restore — just the swap back
    # of the plugin layer, which deletes the new build with no pip call.
    h.svc.fail_persist_on = {0}
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(RuntimeError, match="manifest persist failed"):
        await h.installer().install("tai42/toolbox")
    # The layer build was the only pip call; nothing persisted, so no restore.
    assert [c[0] for c in h.pip.calls] == ["install"]
    assert h.svc.writes == []
    assert h.plugins_dir is not None
    assert layer_inputs(h) is None
    # The first layer build made the layer's directory, so the swap back removes it whole.
    assert not (h.plugins_dir / "layer").exists()


async def test_install_unwind_restores_the_layer_build_in_use_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    other = make_spec(
        name="other",
        package="tai42-other",
        provides=[{"kind": "tool", "name": "other-tool", "module": "other.tools", "description": "d"}],
    )
    h.registry.resolved = make_resolved(other, version="2.0.0")
    await h.installer().install("tai42/other")
    before = layer_inputs(h)
    h.svc.fail_persist_on = {h.svc.calls}
    h.registry.resolved = make_resolved(make_spec())

    with pytest.raises(RuntimeError, match="manifest persist failed") as caught:
        await h.installer().install("tai42/toolbox")

    # One pip call built the layer from both plugins; the unwind put the earlier build
    # back as current with no pip call, and says so on the raised error.
    assert before == ["tai42/other 2.0.0"]
    assert len(h.pip.calls) == 2
    assert "tai42-other==2.0.0" in h.pip.calls[1]
    assert "tai42-toolbox==1.0.0" in h.pip.calls[1]
    assert layer_inputs(h) == before
    assert "the previous plugin environment was restored" in (caught.value.__notes__ or [])


async def test_install_reload_failure_restores_manifest_and_swaps_the_layer_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    # The apply persists but its local reload fails afterwards (FleetBroadcastError):
    # the change landed, so the unwind must restore the manifest through the pipeline.
    h.svc.fail_reload_on = {0}
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(FleetBroadcastError, match="reload failed"):
        await h.installer().install("tai42/toolbox")
    # Manifest patched then restored (the saved pre-patch dict = {}).
    assert h.svc.writes[-1] == {}
    # Two applies (forward + converge-back); the layer build was the only pip call and
    # was swapped back.
    assert h.svc.calls == 2
    assert len(h.pip.calls) == 1
    assert layer_inputs(h) is None


async def test_install_broadcast_failure_after_persist_restores_manifest_and_swaps_the_layer_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    # The apply persists and the local reload succeeds, but the FLEET BROADCAST then
    # raises. ConfigService wraps that raw broadcast fault as a FleetBroadcastError with
    # the bus-unreachable report — so the change LANDED and the installer's persist
    # detector (persisted=True on a FleetBroadcastError) MUST restore the manifest. This
    # is the half-write the wrap prevents: without it the raw error would read
    # persisted=False, skip the restore, yet still swap the layer back.
    h.svc.fail_broadcast_on = {0}
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(FleetBroadcastError, match="broadcast failed"):
        await h.installer().install("tai42/toolbox")
    # Manifest patched then RESTORED to the saved pre-patch dict ({}): no half-write.
    assert h.svc.writes[-1] == {}
    # Two applies (forward patch + converge-back restore), and the layer is swapped back —
    # the manifest never references a package the layer no longer holds.
    assert h.svc.calls == 2
    assert layer_inputs(h) is None


async def test_install_store_failure_full_unwind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.store.record_error = RuntimeError("pg down")
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(RuntimeError, match="pg down"):
        await h.installer().install("tai42/toolbox")
    assert h.svc.writes[-1] == {}  # restored
    assert h.svc.calls == 2  # restore apply (converge-back)
    assert layer_inputs(h) is None


async def test_an_install_unwind_keeps_a_manifest_edit_another_door_landed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.store.record_error = RuntimeError("pg down")
    h.registry.resolved = make_resolved(make_spec())
    kept = {"title": "kept", "module": "kept_mod"}
    another_door_writes_during_the_row_record(h, kept)
    with pytest.raises(RuntimeError, match="pg down"):
        await h.installer().install("tai42/toolbox")
    assert h.cm._manifest == {"tools": [kept]}


async def test_install_unwind_substep_failure_escalates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.svc.fail_reload_on = {0}  # forward apply persists then its reload fails

    def _swap_back_fails(self: OperationChange) -> None:
        raise OSError("current symlink not writable")

    monkeypatch.setattr(OperationChange, "swap_back", _swap_back_fails)
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(InstallUnwindError) as exc:
        await h.installer().install("tai42/toolbox")
    # The swap back runs first and fails, so it escalates before any manifest restore.
    assert isinstance(exc.value.step_error, FleetBroadcastError)
    assert isinstance(exc.value.unwind_error, OSError)
    assert h.svc.calls == 1


async def test_install_compose_failure_is_manifest_compose_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # A composed manifest whose RESOLVED projection fails the schema is a registry-spec
    # + local-manifest fault: the pipeline raises inside the transaction (nothing
    # persists) and the installer maps that ManifestSchemaError to the typed compose error
    # (a 500), then swaps the plugin layer back. Here a pre-existing api_tools entry carries
    # a non-bool literal, so the resolved compose fails Manifest.model_validate.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness(manifest={"api_tools": {"expose_destructive": "not-a-bool"}})
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(ManifestComposeError) as exc:
        await h.installer().install("tai42/toolbox")
    assert "input_value=" not in str(exc.value)
    # Nothing persisted; the layer is swapped back.
    assert h.svc.writes == []
    assert [c[0] for c in h.pip.calls] == ["install"]
    assert layer_inputs(h) is None


async def test_install_env_marker_on_non_string_field_validates_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    # A composed manifest that sets a NON-STRING field via !ENV must validate against
    # the RESOLVED value, not the literal marker string. The pipeline materializes the
    # marker before Manifest.model_validate, so the install succeeds and the preserved
    # !ENV marker persists verbatim — the resolved bool never bakes in. Validating the
    # PRESERVED document instead would reject "!ENV ${EXPOSE_DESTRUCTIVE}" as an invalid
    # bool and 500 the install even though the resolved manifest is valid.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    monkeypatch.setenv("EXPOSE_DESTRUCTIVE", "true")
    marker = "!ENV ${EXPOSE_DESTRUCTIVE}"
    h = Harness(manifest={"api_tools": {"expose_destructive": marker}})
    spec = make_spec(provides=[{"kind": "tool", "name": "gen-uuid", "module": "pkg.tools.uuid", "description": "d"}])
    h.registry.resolved = make_resolved(spec, version="1.0.0")

    result = await h.installer().install("tai42/toolbox")

    # The resolved expose_destructive=true is a valid bool, so the install succeeded; the
    # persisted manifest carries both the patched tool AND the untouched !ENV marker.
    persisted = h.svc.writes[-1]
    assert persisted["tools"] == [{"title": "pkg.tools.uuid", "module": "pkg.tools.uuid"}]
    assert persisted["api_tools"]["expose_destructive"] == marker
    # One apply persisted + reloaded + broadcast, and the attribution row was written.
    assert h.svc.calls == 1
    assert result["reload"].local["reloaded"] is True
    assert h.store.record_calls[-1][0] == "tai42/toolbox"


async def test_install_backend_needs_bus_maps_to_manifest_compose_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # A plugin that registers a backend on a busless deployment fails the pipeline's
    # backend-needs-bus invariant. The marketplace surface translates only its own error
    # family, so the installer maps that refusal to the typed compose error — a loud,
    # attributed 500 carrying the "Set TAI_BUS_REDIS_URL" message — rather than letting
    # the RuntimeError escape untyped. Nothing persists; the layer is swapped back.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.svc.raise_on_validate = BackendNeedsBusError(
        "Refusing a config that registers a task backend ('pkg.backend') with no worker bus. Set TAI_BUS_REDIS_URL."
    )
    spec = make_spec(provides=[{"kind": "backend", "name": "worker", "module": "pkg.backend", "description": "d"}])
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(ManifestComposeError, match="TAI_BUS_REDIS_URL"):
        await h.installer().install("tai42/toolbox")
    assert h.svc.writes == []
    assert layer_inputs(h) is None


# -- install: unwind reload-back escalation ----------------------------------


async def test_install_unwind_reload_back_failure_escalates(monkeypatch: pytest.MonkeyPatch) -> None:
    # The forward apply (call 0) persists then its reload fails, triggering the
    # unwind; the layer is swapped back, then the unwind's restore apply (call 1) fails
    # its reload too. That failed sub-step escalates to InstallUnwindError.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.svc.fail_reload_on = {0, 1}  # forward apply AND the unwind restore apply both fail their reload
    spec = make_spec()
    h.registry.resolved = make_resolved(spec)
    with pytest.raises(InstallUnwindError) as exc:
        await h.installer().install("tai42/toolbox")
    assert isinstance(exc.value.step_error, FleetBroadcastError)
    assert isinstance(exc.value.unwind_error, FleetBroadcastError)
    # The layer build was the only pip call, and it was swapped back before the restore.
    assert [c[0] for c in h.pip.calls] == ["install"]
    assert layer_inputs(h) is None


# -- install: forward-reload route-collision recovery ------------------------


def _collision_forward(monkeypatch: pytest.MonkeyPatch, *, span_release_error: str | None = None):
    """Stub the forward provides reload to fail with a cross-owner route collision.

    Mirrors production: the manifest persisted, but the reload mounted the remapped item at
    its declared base, so it raises ``FleetBroadcastError`` whose ``__cause__`` is a
    ``CrossOwnerRouteCollisionError`` (``raise ... from`` sets the cause, as ConfigService does)."""
    from tai42_skeleton.app.bus.models import FleetResult
    from tai42_skeleton.app.route_registry import CrossOwnerRouteCollisionError
    from tai42_skeleton.marketplace import env_apply

    collision = CrossOwnerRouteCollisionError(
        "route GET /api/x (owner a) collides with GET /api/x (owner b) — "
        "one owner per route shape; remap the mount base to resolve"
    )

    async def _forward(svc: Any, _spec: Any, mutator: Any, **_kwargs: Any) -> Any:
        await svc.apply_change(mutator)
        raise FleetBroadcastError(
            "reload_config",
            FleetResult(op="reload_config", reachable=True),
            collision,
            span_release_error=span_release_error,
        ) from collision

    monkeypatch.setattr(env_apply, "apply_provides_change", _forward)


def _route(base: str) -> Any:
    from tai42_skeleton.marketplace.routes import ResolvedRoute

    return ResolvedRoute(
        item="r",
        kind="router",
        base=base,
        default_base="clash",
        path="/x",
        full_path=f"/api/{base}/x",
        methods=("GET",),
        public=True,
    )


async def test_commit_install_recovers_a_remapped_route_collision(monkeypatch: pytest.MonkeyPatch) -> None:
    # The forward reload collides at the declared base; the recovery records the row (with the
    # resolved mounts) and remounts authoritatively via reapply_manifest at the resolved base.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    inst = h.installer()
    spec = make_spec()
    resolved = make_resolved(spec, version="1.0.0")
    _collision_forward(monkeypatch)

    result, environment_notes = await inst._commit_install(
        "tai42/toolbox", "1.0.0", spec, "pypi", resolved, {"r": "remap"}, [_route("remap")], None, None, None
    )

    assert environment_notes == []
    # The row was recorded with the resolved mounts, and the result is the remount's apply.
    assert h.store.record_calls[-1][0] == "tai42/toolbox"
    assert h.store.record_calls[-1][10] == {"r": "remap"}
    assert result.local == {"reloaded": True}
    assert "store:delete" not in h.events
    # The failed forward reload ran no roll, so the recovery reload decides one from its own report.
    assert h.svc.reapply_calls[-1] == {"continues": None}


@pytest.mark.parametrize(
    ("recovery_release_error", "expected"),
    [
        (None, "OSError: the forward release failed"),
        (
            "OSError: the recovery release failed",
            "OSError: the forward release failed; OSError: the recovery release failed",
        ),
    ],
)
async def test_a_recovered_collision_keeps_the_forward_write_s_span_release_error(
    monkeypatch: pytest.MonkeyPatch, recovery_release_error: str | None, expected: str
) -> None:
    import dataclasses

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    inst = h.installer()
    spec = make_spec()
    resolved = make_resolved(spec, version="1.0.0")
    _collision_forward(monkeypatch, span_release_error="OSError: the forward release failed")
    original = h.svc.reapply_manifest

    async def _reapply(**continuation: Any) -> Any:
        result = await original(**continuation)
        return dataclasses.replace(result, span_release_error=recovery_release_error)

    monkeypatch.setattr(h.svc, "reapply_manifest", _reapply)

    result, _environment_notes = await inst._commit_install(
        "tai42/toolbox", "1.0.0", spec, "pypi", resolved, {"r": "remap"}, [_route("remap")], None, None, None
    )

    assert result.span_release_error == expected


async def test_commit_install_unwinds_when_the_recovery_remount_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    # If the recovery remount itself fails, the row is dropped, the manifest is unwound, and
    # the error re-raised — no silent half-install.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    inst = h.installer()
    spec = make_spec()
    resolved = make_resolved(spec, version="1.0.0")
    _collision_forward(monkeypatch)

    # The recovery remount raises; the unwind's reversal then lands.
    async def _reapply(**_continuation: Any) -> Any:
        raise RuntimeError("remount build failed")

    monkeypatch.setattr(h.svc, "reapply_manifest", _reapply)

    with pytest.raises(RuntimeError, match="remount build failed"):
        await inst._commit_install(
            "tai42/toolbox", "1.0.0", spec, "pypi", resolved, {"r": "remap"}, [_route("remap")], None, None, None
        )

    assert "store:delete" in h.events  # the row recorded before the failed remount is dropped
    assert h.store.rows == {}
    assert h.cm._manifest == {}  # the provides patch is reversed


# -- install: a skill item's files --------------------------------------------


def _stored_at_the_manifest_write(world: SkillWorld, folder: str) -> list[dict[str, bytes]]:
    """Record, at each manifest write, the objects the provider holds under ``folder`` at that moment."""
    seen: list[dict[str, bytes]] = []
    write = world.h.svc._write

    def recording(document: dict[str, Any]) -> Any:
        seen.append(world.stored(folder))
        return write(document)

    world.h.svc._write = recording  # type: ignore[method-assign]
    return seen


async def test_an_install_writes_the_skill_s_files_before_its_manifest_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    with skill_world(monkeypatch) as world:
        spec = skill_spec()
        world.lay(spec)
        world.h.registry.resolved = make_resolved(spec)
        seen = _stored_at_the_manifest_write(world, version_folder("1.0.0"))

        await world.h.installer().install("tai42/toolbox")

    expected = {path: text.encode("utf-8") for path, text in NOTES_FILES.items()}
    assert seen[0] == expected
    assert world.stored(version_folder("1.0.0")) == expected
    assert world.stored_records(version_folder("1.0.0")) == dict.fromkeys(NOTES_FILES, INSTALLED_SKILL_RECORD)
    assert world.h.svc.writes[-1]["skills"] == [{"name": "notes", "version": "1.0.0", "description": "Take notes"}]


async def test_an_install_writes_no_byte_code_pip_compiled_into_the_skill_s_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        spec = skill_spec()
        world.lay(spec)
        world.h.registry.resolved = make_resolved(spec)

        await world.h.installer().install("tai42/toolbox")

    assert sorted(world.stored(version_folder("1.0.0"))) == sorted(NOTES_FILES)
    assert sorted(world.stored_records(version_folder("1.0.0"))) == sorted(NOTES_FILES)


async def test_a_failed_install_step_after_the_write_removes_the_folder_the_install_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        spec = skill_spec()
        world.lay(spec)
        world.h.registry.resolved = make_resolved(spec)
        world.h.svc.fail_persist_on = {0}
        seen = _stored_at_the_manifest_write(world, version_folder("1.0.0"))

        with pytest.raises(RuntimeError, match="manifest persist failed"):
            await world.h.installer().install("tai42/toolbox")

    assert sorted(seen[0]) == sorted(NOTES_FILES)
    assert world.stored(version_folder("1.0.0")) == {}
    assert world.stored_records(version_folder("1.0.0")) == {}
    assert layer_inputs(world.h) is None


async def test_an_install_unwind_reverts_the_skill_s_entry_before_it_removes_the_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        spec = skill_spec()
        world.lay(spec)
        world.h.registry.resolved = make_resolved(spec)
        world.h.svc.fail_reload_on = {0}
        seen = _stored_at_the_manifest_write(world, version_folder("1.0.0"))

        with pytest.raises(FleetBroadcastError):
            await world.h.installer().install("tai42/toolbox")

    # The forward write and the unwind's revert both saw the folder; it is gone after the revert.
    assert [sorted(stored) for stored in seen] == [sorted(NOTES_FILES), sorted(NOTES_FILES)]
    assert world.h.cm._manifest.get("skills", []) == []
    assert world.stored(version_folder("1.0.0")) == {}


async def test_a_failed_install_step_after_the_write_keeps_a_folder_the_install_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        world.stage_installed("1.0.0", {"SKILL.md": "# Notes, as an earlier install wrote them\n"})
        spec = skill_spec()
        world.lay(spec)
        world.h.registry.resolved = make_resolved(spec)
        world.h.svc.fail_persist_on = {0}

        with pytest.raises(RuntimeError, match="manifest persist failed"):
            await world.h.installer().install("tai42/toolbox")

    expected = {path: text.encode("utf-8") for path, text in NOTES_FILES.items()}
    assert world.stored(version_folder("1.0.0")) == expected
    assert world.stored_records(version_folder("1.0.0")) == dict.fromkeys(NOTES_FILES, INSTALLED_SKILL_RECORD)


def _fail_the_upload(world: SkillWorld, monkeypatch: pytest.MonkeyPatch, *, under: str, nth: int) -> None:
    """Make the provider's ``nth`` upload (from 1) of a file under the folder ``under`` raise, as a full disk does."""
    upload_bytes = world.provider.upload_bytes
    seen: list[str] = []

    async def failing(path: str, data: bytes, content_type: str | None = None) -> None:
        if path.startswith(f"{under}/"):
            seen.append(path)
            if len(seen) == nth:
                raise OSError("disk full")
        await upload_bytes(path, data, content_type)

    monkeypatch.setattr(world.provider, "upload_bytes", failing)


@pytest.mark.parametrize(
    ("under", "nth"),
    [(version_folder("1.0.0"), 2), (version_folder("1.0.0", "extra"), 1)],
    ids=["second-file-of-a-folder", "second-item"],
)
async def test_an_install_whose_skill_write_fails_part_way_leaves_no_folder_behind(
    monkeypatch: pytest.MonkeyPatch, under: str, nth: int
) -> None:
    with skill_world(monkeypatch) as world:
        spec = skill_spec(provides=[skill_item(), skill_item("extra", "skills/extra")])
        world.lay(spec, {SKILL_FOLDER: NOTES_FILES, "skills/extra": NOTES_FILES})
        world.h.registry.resolved = make_resolved(spec)
        _fail_the_upload(world, monkeypatch, under=under, nth=nth)

        with pytest.raises(OSError, match="disk full"):
            await world.h.installer().install("tai42/toolbox")

    assert world.provider.items == {}
    assert world.records.records == {}
    assert world.h.cm._manifest.get("skills", []) == []
    assert world.h.store.record_calls == []
    assert layer_inputs(world.h) is None


async def test_an_install_whose_skill_folder_holds_no_file_is_refused_and_unwinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        spec = skill_spec()
        world.lay(spec, {"skills/other": NOTES_FILES})
        world.h.registry.resolved = make_resolved(spec)

        with pytest.raises(SkillPathEmptyError) as refused:
            await world.h.installer().install("tai42/toolbox")

    assert str(refused.value) == "plugin item notes: skill path skills/notes holds no file in the installed package"
    assert world.provider.items == {}
    assert world.h.svc.writes == []
    assert world.h.store.record_calls == []
    assert layer_inputs(world.h) is None


async def test_an_install_without_a_storage_provider_refuses_a_skill_item_before_pip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
        spec = skill_spec()
        world.h.registry.resolved = make_resolved(spec)

        with pytest.raises(NoStorageProviderError, match=r"^storage needs a storage-provider plugin$"):
            await world.h.installer().install("tai42/toolbox")
        with pytest.raises(NoStorageProviderError, match=r"^storage needs a storage-provider plugin$"):
            await world.h.installer().preview("tai42/toolbox")

    assert_no_pip(world.h)


async def test_an_install_without_the_stored_file_store_refuses_a_skill_item_before_pip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        monkeypatch.setattr(ownership_module, "_choice", ownership_module._Choice(None))
        spec = skill_spec()
        world.h.registry.resolved = make_resolved(spec)

        with pytest.raises(NotSupportedError, match=r"^the stored file store is not configured: set TAI_DATABASE_"):
            await world.h.installer().install("tai42/toolbox")
        with pytest.raises(NotSupportedError, match=r"^the stored file store is not configured: set TAI_DATABASE_"):
            await world.h.installer().preview("tai42/toolbox")

    assert_no_pip(world.h)
