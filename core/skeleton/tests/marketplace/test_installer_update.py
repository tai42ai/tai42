"""The update flow: one-write replace, collision pre-flight, unwind escalation, upgrade-all."""

from __future__ import annotations

import importlib.metadata
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tai42_contract.plugins import PluginSpec

from tai42_skeleton.app import instance
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.marketplace import candidate as candidate_module
from tai42_skeleton.marketplace.errors import (
    InstallStateError,
    InstallUnwindError,
    LocalStateError,
    MalformedRefError,
    ManifestCollisionError,
    OperationInProgressError,
    PipFailedError,
    PipUnavailableError,
    PluginDependencyConflictError,
    RegistryResponseError,
)
from tai42_skeleton.marketplace.manifest_patch import apply_provides
from tai42_skeleton.marketplace.skill_files import installed_skill_item_folder
from tai42_skeleton.marketplace.store import InstallRecord
from tai42_skeleton.marketplace.unwind import ENVIRONMENT_RESTORED, NEW_BUILD_KEPT
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.operations.errors import ConflictError, NotSupportedError
from tai42_skeleton.storage import ownership as ownership_module
from tai42_skeleton.template import NoStorageProviderError

from .._fakes.caller_reach import bound_caller
from .._fakes.owned_records import FixtureRecord, registered_records
from ._installer_fakes import (
    GH_ARTIFACT,
    GH_ARTIFACT_OLD,
    Harness,
    another_door_writes_and_the_reload_fails,
    assert_no_pip,
    fake_verified_fetch,
    layer_builds,
    layer_inputs,
    server_inputs,
    tool_provides,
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
from ._specs import connector_item, make_resolved, make_spec, mcp_server_item, skill_item, tool_item

# -- update ------------------------------------------------------------------


async def test_update_happy_replaces_row_in_one_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.old"))
    new = make_spec(version="2.0.0", provides=tool_provides("pkg.new"))
    h = Harness(manifest={"tools": [{"title": "pkg.old", "module": "pkg.old"}]})
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")

    result = await h.installer().update("tai42/toolbox")

    assert result["version"] == "2.0.0"
    # One RMW: old removed, new applied.
    assert h.svc.writes[-1]["tools"] == [{"title": "pkg.new", "module": "pkg.new"}]
    assert h.store.record_calls[-1][1] == "2.0.0"


def _relay_spec(version: str, url: str) -> PluginSpec:
    """An all-mcp-server spec (no ``contract``) providing the server ``relay`` at ``url``."""
    return PluginSpec.model_validate(
        {
            "spec_version": 1,
            "namespace": "tai42",
            "name": "toolbox",
            "package": "tai42-toolbox",
            "version": version,
            "description": "A test plugin",
            "license": "Apache-2.0",
            "categories": ["dev"],
            "provides": [
                {"kind": "mcp-server", "name": "relay", "mcp": {"type": "http", "url": url}, "description": "d"}
            ],
        }
    )


@pytest.mark.parametrize(
    "selection",
    [
        pytest.param({"include": ["relay_send"], "exclude": []}, id="include"),
        pytest.param({"include": [], "exclude": ["relay_delete"]}, id="exclude"),
    ],
)
async def test_update_keeps_an_mcp_entrys_tool_selection(monkeypatch: pytest.MonkeyPatch, selection) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = _relay_spec("1.0.0", "https://old.example.com/mcp")
    new = _relay_spec("2.0.0", "https://new.example.com/mcp")
    stored = {"title": "relay", "config": {"type": "http", "url": "https://old.example.com/mcp"}, **selection}
    h = Harness(manifest={"mcp": [stored]})
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0", contract_range=None)

    await h.installer().update("tai42/toolbox")

    (relay,) = h.svc.writes[-1]["mcp"]
    assert relay["config"]["url"] == "https://new.example.com/mcp"
    assert (relay["include"], relay["exclude"]) == (selection["include"], selection["exclude"])


async def test_an_update_moving_a_plugin_from_the_layer_to_its_own_server_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.old"))
    h.registry.resolved = make_resolved(old, version="1.0.0")
    await h.installer().install("tai42/toolbox")
    assert layer_inputs(h) == ["tai42/toolbox 1.0.0"]
    new = make_spec(version="2.0.0", provides=[mcp_server_item()], contract=None)
    h.registry.resolved = make_resolved(new, version="2.0.0", contract_range=None)

    await h.installer().update("tai42/toolbox")

    # The layer is rebuilt without the plugin and the server package gets its own
    # environment; no pip call ever uninstalls.
    assert layer_inputs(h) == []
    assert server_inputs(h, "tai42-toolbox") == ["tai42/toolbox 2.0.0"]
    assert all("uninstall" not in call for call in h.pip.calls)
    assert h.store.rows["tai42/toolbox"].version == "2.0.0"


async def test_an_update_of_an_in_process_plugin_rebuilds_the_layer_and_never_uninstalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.old"))
    new = make_spec(version="2.0.0", provides=tool_provides("pkg.new"))
    h = Harness(manifest={"tools": [{"title": "pkg.old", "module": "pkg.old"}]})
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")

    await h.installer().update("tai42/toolbox")

    (call,) = h.pip.calls
    assert call[0] == "install"
    assert call[-1] == "tai42-toolbox==2.0.0"
    assert layer_inputs(h) == ["tai42/toolbox 2.0.0"]


async def test_a_refused_update_build_opens_with_cannot_update(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.old"))
    new = make_spec(version="2.0.0", provides=tool_provides("pkg.new"))
    h = Harness(manifest={"tools": [{"title": "pkg.old", "module": "pkg.old"}]})
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")

    async def unresolvable(args: list[str], /, *, env: Any = None) -> str:
        raise PipFailedError(args, 1, "ERROR: Cannot install tai42-toolbox==2.0.0\nERROR: ResolutionImpossible")

    h.pip = cast(Any, unresolvable)

    with pytest.raises(PluginDependencyConflictError) as caught:
        await h.installer().update("tai42/toolbox")

    assert str(caught.value).startswith("cannot update tai42/toolbox 2.0.0: its dependencies conflict")


async def test_update_same_version_is_state_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    spec = make_spec(version="1.0.0")
    h = Harness()
    h.store.preload(spec, version="1.0.0")
    h.registry.resolved = make_resolved(spec, version="1.0.0")
    with pytest.raises(InstallStateError, match=r"already at 1\.0\.0"):
        await h.installer().update("tai42/toolbox", "1.0.0")


@pytest.mark.parametrize("step", ["update", "preview"])
async def test_an_update_naming_no_version_never_moves_to_an_older_one(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # The registry's own pick is the last published version, here a fix of an older line.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.store.preload(make_spec(version="2.0.0"), version="2.0.0")
    h.registry.versions_map = {"tai42/toolbox": [_published_row("1.5.1"), _published_row("2.0.0")]}
    h.registry.resolved = make_resolved(make_spec(version="1.5.1"), version="1.5.1")

    with pytest.raises(InstallStateError) as refused:
        await getattr(h.installer(), step)("tai42/toolbox")

    assert str(refused.value) == (
        "tai42/toolbox has no newer version to update to: 2.0.0 is the latest compatible version"
    )
    assert h.registry.resolve_calls == []
    assert h.store.rows["tai42/toolbox"].version == "2.0.0"


async def test_an_update_naming_no_version_moves_to_the_newest_compatible_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.store.preload(make_spec(version="2.0.0"), version="2.0.0")
    h.registry.versions_map = {
        "tai42/toolbox": [
            _published_row("1.5.1"),
            _published_row("9.0.0", contract_range=">=9,<10"),
            _published_row("2.1.0"),
            _published_row("2.0.0"),
        ]
    }
    h.registry.resolved = make_resolved(make_spec(version="2.1.0"), version="2.1.0")

    await h.installer().update("tai42/toolbox")

    assert h.registry.resolve_calls == [("tai42", "toolbox", "2.1.0")]
    assert h.store.rows["tai42/toolbox"].version == "2.1.0"


async def test_a_failed_update_puts_the_row_back_as_it_was_before_its_manifest_reversal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.store.preload(make_spec(version="1.0.0"), version="1.0.0")
    before = h.store.rows["tai42/toolbox"]
    h.registry.resolved = make_resolved(make_spec(version="2.0.0"), version="2.0.0")
    h.svc.fail_reload_on = {0}

    with pytest.raises(FleetBroadcastError, match="reload failed"):
        await h.installer().update("tai42/toolbox")

    assert h.store.rows["tai42/toolbox"] == before
    order = [e for e in h.events if e in ("store:record", "store:restore", "cm:write")]
    assert order == ["store:record", "cm:write", "store:restore", "cm:write"]


async def test_update_unknown_ref_is_not_installed() -> None:
    h = Harness()
    with pytest.raises(InstallStateError) as exc:
        await h.installer().update("tai42/gone")
    assert exc.value.not_installed is True


async def test_update_bad_ref_raises_malformed_ref_error() -> None:
    # A malformed ref that names no install is the caller's typed MalformedRefError
    # (a 400) — matching install — never a phantom 404 from a not-installed lookup.
    h = Harness()
    with pytest.raises(MalformedRefError, match="namespace/name"):
        await h.installer().update("noslash")


@pytest.mark.parametrize("step", ["update", "preview", "install"])
async def test_an_installed_registry_row_whose_stored_ref_does_not_parse_is_corrupt_local_state(step: str) -> None:
    h = Harness()
    h.store.rows["noslash"] = InstallRecord(
        ref="noslash", version="1.0.0", source="pypi", spec={}, installed_at=datetime.now(UTC)
    )

    with pytest.raises(LocalStateError, match="the stored ref 'noslash' is corrupt"):
        await getattr(h.installer(), step)("noslash")

    assert h.registry.resolve_calls == []


async def test_update_pipless_fails_after_resolve_for_packaged_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pip presence is now checked AFTER the resolve (the delivery form must be known
    # first — a descriptor-only spec needs no pip), so a pipless environment fails the
    # update of a PACKAGED spec, after the resolve counted, before any pip work.
    def _no_pip() -> None:
        raise PipUnavailableError("no pip")

    monkeypatch.setattr(candidate_module, "ensure_pip_available", _no_pip)
    old = make_spec(version="1.0.0")
    new = make_spec(version="2.0.0")
    h = Harness()
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")
    with pytest.raises(PipUnavailableError):
        await h.installer().update("tai42/toolbox")
    # The resolve ran (the pip check now follows it); no pip command was issued.
    assert h.registry.resolve_calls != []
    assert h.pip.calls == []


async def test_update_unwind_restores_the_old_github_build_with_no_fetch_or_pip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    calls = fake_verified_fetch(monkeypatch)
    old = make_spec(version="1.0.0")
    new = make_spec(version="2.0.0")
    h = Harness()
    h.registry.resolved = make_resolved(
        old,
        source="github",
        version="1.0.0",
        repository_url="https://github.com/tai42ai/toolbox",
        tag="v1.0.0",
        artifact_ref=GH_ARTIFACT_OLD,
        sha256="1" * 64,
    )
    await h.installer().install("tai42/toolbox")
    h.registry.resolved = make_resolved(
        new,
        source="github",
        version="2.0.0",
        repository_url="https://github.com/tai42ai/toolbox",
        tag="v2.0.0",
        artifact_ref=GH_ARTIFACT,
        sha256="2" * 64,
    )
    h.svc.fail_reload_on = {h.svc.calls}  # the update apply persists then its reload fails -> unwind

    with pytest.raises(FleetBroadcastError, match="reload failed") as caught:
        await h.installer().update("tai42/toolbox")

    # Verified fetch: the old pin at install, then the new pin at update; the unwind
    # fetches nothing.
    assert [(c["artifact_ref"], c["sha256"]) for c in calls] == [(GH_ARTIFACT_OLD, "1" * 64), (GH_ARTIFACT, "2" * 64)]
    # One pip call per build; the unwind swaps the old build back with no pip call, before
    # the manifest reversal's write and reload.
    assert len(h.pip.calls) == 2
    tail = [e for e in h.events if e in ("cm:write", "pip", "reload")]
    assert tail[-4:] == ["cm:write", "reload", "cm:write", "reload"]
    assert layer_inputs(h) == ["tai42/toolbox 1.0.0"]
    assert "the previous plugin environment was restored" in (caught.value.__notes__ or [])


# -- update: collision pre-flight --------------------------------------------


async def test_update_same_module_rename_does_not_self_collide(monkeypatch: pytest.MonkeyPatch) -> None:
    # The new spec re-provides the SAME module the old spec already wrote to the
    # manifest (a version bump that keeps the module path). The pre-flight removes
    # the OLD spec's entries in memory BEFORE the collision check, so the shared
    # module must NOT be read as a self-collision — the update proceeds to pip.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.same"))
    new = make_spec(version="2.0.0", provides=tool_provides("pkg.same"))
    h = Harness(manifest={"tools": [{"title": "pkg.same", "module": "pkg.same"}]})
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")

    result = await h.installer().update("tai42/toolbox")

    assert result["version"] == "2.0.0"
    assert h.pip.calls  # proceeded past the (non-)collision to the layer build
    # One RMW keeps the single shared-module entry (removed then re-applied).
    assert h.svc.writes[-1]["tools"] == [{"title": "pkg.same", "module": "pkg.same"}]


async def test_update_genuine_collision_refuses_before_pip(monkeypatch: pytest.MonkeyPatch) -> None:
    # The new spec's module collides with a FOREIGN manifest entry (one that does
    # not belong to the old spec, so removing the old entries does not clear it).
    # That is a real update-side collision: a 409 raised BEFORE any pip call.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.old"))
    new = make_spec(version="2.0.0", provides=tool_provides("pkg.foreign"))
    h = Harness(
        manifest={
            "tools": [
                {"title": "pkg.old", "module": "pkg.old"},
                {"title": "other-plugin", "module": "pkg.foreign"},
            ]
        }
    )
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")
    with pytest.raises(ManifestCollisionError, match=r"pkg\.foreign"):
        await h.installer().update("tai42/toolbox")
    assert_no_pip(h)


async def test_an_update_asks_the_names_it_adds_and_not_those_its_installed_version_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(package=None, version="1.0.0", contract=None, provides=[connector_item("acme")])
    new = make_spec(
        package=None, version="2.0.0", contract=None, provides=[connector_item("acme"), connector_item("other")]
    )
    h = Harness()
    apply_provides(h.cm._manifest, old)
    h.holders["acme"] = "connector acme"
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0", contract_range=None)

    await h.installer().update("tai42/toolbox")

    assert [entry["connector"]["id"] for entry in h.svc.writes[-1]["connectors"]] == ["acme", "other"]
    assert h.names_asked == [["other"], ["other"]]

    h.store.preload(old, version="1.0.0")
    h.holders["other"] = "the platform"
    h.cm._manifest.clear()
    apply_provides(h.cm._manifest, old)
    with pytest.raises(ManifestCollisionError, match=r"^other is taken by the platform$"):
        await h.installer().update("tai42/toolbox")


async def test_a_refused_update_preview_leaves_the_stores_shared_document_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The store may serve one shared document to every reader; the remove-then-collide
    # preview works on a copy it owns, so the document stays as stored.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.old"))
    new = make_spec(version="2.0.0", provides=tool_provides("pkg.foreign"))
    stored_tools = [{"title": "pkg.old", "module": "pkg.old"}, {"title": "other-plugin", "module": "pkg.foreign"}]
    h = Harness(manifest={"tools": [dict(entry) for entry in stored_tools]})
    shared = h.cm._manifest
    monkeypatch.setattr(h.cm, "read_manifest_preserved", lambda: shared)
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")

    with pytest.raises(ManifestCollisionError, match=r"pkg\.foreign"):
        await h.installer().update("tai42/toolbox")

    assert shared == {"tools": stored_tools}


# -- update: unwind escalation -----------------------------------------------


async def _updated_with_an_undo(monkeypatch: pytest.MonkeyPatch, *, unconfirmed: bool) -> tuple[Harness, list[str]]:
    """An installed 1.0.0 whose landed update to 2.0.0 is undone, and the notes on its error."""
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.registry.resolved = make_resolved(make_spec(version="1.0.0"), version="1.0.0")
    await h.installer().install("tai42/toolbox")
    h.registry.resolved = make_resolved(make_spec(version="2.0.0"), version="2.0.0")
    h.svc.fail_reload_on = {h.svc.calls}
    if unconfirmed:
        h.svc.unconfirmed_on = {h.svc.calls + 1}
    with pytest.raises(FleetBroadcastError, match="reload failed") as caught:
        await h.installer().update("tai42/toolbox")
    assert layer_inputs(h) == ["tai42/toolbox 1.0.0"]
    assert h.store.rows["tai42/toolbox"].version == "1.0.0"
    return h, caught.value.__notes__


async def test_an_undone_update_deletes_the_new_build_once_every_worker_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h, notes = await _updated_with_an_undo(monkeypatch, unconfirmed=False)

    assert len(layer_builds(h)) == 1
    assert notes == [ENVIRONMENT_RESTORED]


async def test_an_undone_update_a_worker_did_not_confirm_keeps_the_new_build_until_the_next_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h, notes = await _updated_with_an_undo(monkeypatch, unconfirmed=True)

    assert len(layer_builds(h)) == 2
    assert notes == [ENVIRONMENT_RESTORED, NEW_BUILD_KEPT]

    await h.installer().update("tai42/toolbox")
    assert len(layer_builds(h)) == 1


async def test_an_update_undo_refused_at_its_build_escalates_with_nothing_written_by_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The update apply (call 0) persists then its propagation fails, triggering the unwind;
    # the unwind's one restore write (call 1) is then refused at its build. A failed
    # unwind sub-step escalates to InstallUnwindError carrying both the original step
    # error and the unwind error.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    old = make_spec(version="1.0.0", provides=tool_provides("pkg.old"))
    new = make_spec(version="2.0.0", provides=tool_provides("pkg.new"))
    h = Harness(manifest={"tools": [{"title": "pkg.old", "module": "pkg.old"}]})
    h.store.preload(old, version="1.0.0")
    h.registry.resolved = make_resolved(new, version="2.0.0")
    h.svc.fail_reload_on = {0}
    h.svc.refuse_build_on = {1}

    with pytest.raises(InstallUnwindError) as exc:
        await h.installer().update("tai42/toolbox")
    assert isinstance(exc.value.step_error, FleetBroadcastError)
    assert isinstance(exc.value.unwind_error, UnstartableConfigError)
    assert len(h.svc.writes) == 1
    # The refused undo leaves the update whole: its config, its layer and, written again, its row.
    assert [event for event in h.events if event.startswith("store:re")][-2:] == ["store:restore", "store:record"]
    assert len(h.pip.calls) == 1
    assert layer_inputs(h) == ["tai42/toolbox 2.0.0"]
    assert h.store.rows["tai42/toolbox"].version == "2.0.0"
    assert "what the operation wrote stands; run it again or uninstall the plugin" in str(exc.value)


# -- upgrade-all --------------------------------------------------------------


def _published_row(version: str, contract_range: str = ">=0.1,<1.0") -> dict[str, Any]:
    return {"version": version, "status": "published", "contract_range": contract_range}


async def test_upgrade_all_reports_every_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    # One batch, four refs, one of each outcome — and the report is COMPLETE:
    # the failed ref never truncates the entries after it.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    up = make_spec(name="up", package="pkg-up", provides=tool_provides("pkg.up"))
    current = make_spec(name="current", package="pkg-current", provides=tool_provides("pkg.current"))
    stuck = make_spec(name="stuck", package="pkg-stuck", provides=tool_provides("pkg.stuck"))
    broken = make_spec(name="broken", package="pkg-broken", provides=tool_provides("pkg.broken"))
    h = Harness()
    for spec in (up, current, stuck, broken):
        h.store.preload(spec, version="1.0.0")
    h.registry.versions_map = {
        "tai42/up": [_published_row("1.2.0"), _published_row("1.0.0")],
        "tai42/current": [_published_row("1.0.0"), _published_row("9.0.0", contract_range=">=9,<10")],
        "tai42/stuck": [_published_row("2.0.0", contract_range=">=9,<10")],
        "tai42/broken": RegistryResponseError("registry served garbage", status=None),
    }
    # The one genuinely-upgrading ref drives the ordinary update flow, which
    # re-resolves its picked pin.
    h.registry.resolved = make_resolved(make_spec(name="up", package="pkg-up"), version="1.2.0")

    report = (await h.installer().upgrade_all()).results

    by_ref = {entry["ref"]: entry for entry in report}
    assert [e["ref"] for e in report] == ["tai42/up", "tai42/current", "tai42/stuck", "tai42/broken"]
    assert by_ref["tai42/up"]["outcome"] == "upgraded"
    assert by_ref["tai42/up"]["detail"] == "1.0.0 -> 1.2.0"
    assert by_ref["tai42/current"]["outcome"] == "up-to-date"
    # The newer-but-incompatible version is NAMED, never silently omitted.
    assert "9.0.0" in by_ref["tai42/current"]["detail"]
    assert by_ref["tai42/stuck"]["outcome"] == "no-compatible-version"
    assert "2.0.0" in by_ref["tai42/stuck"]["detail"]
    assert by_ref["tai42/broken"]["outcome"] == "failed"
    assert "registry served garbage" in by_ref["tai42/broken"]["detail"]
    # The update flow resolved the PICKED pin explicitly (latest compatible).
    assert h.registry.resolve_calls == [("tai42", "up", "1.2.0")]
    # The upgraded ref's attribution row was re-stamped with the running cores.
    assert h.store.record_calls[-1][0] == "tai42/up"
    assert h.store.record_calls[-1][8:10] == ("0.1.0", "0.1.0")


async def test_upgrade_all_asks_the_registry_for_the_version_as_it_was_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    h = Harness()
    h.store.preload(make_spec(), version="2024.01.01")
    h.registry.versions_map = {"tai42/toolbox": [_published_row("2024.02.01"), _published_row("2024.01.01")]}
    h.registry.resolved = make_resolved(make_spec(), version="2024.02.01")

    [entry] = (await h.installer().upgrade_all()).results

    assert h.registry.resolve_calls == [("tai42", "toolbox", "2024.02.01")]
    assert (entry["outcome"], entry["detail"]) == ("upgraded", "2024.01.01 -> 2024.02.01")


async def test_upgrade_all_holds_one_lock_across_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    a = make_spec(name="a", package="pkg-a")
    b = make_spec(name="b", package="pkg-b")
    h = Harness()
    h.store.preload(a, version="1.0.0")
    h.store.preload(b, version="1.0.0")
    h.registry.versions_map = {
        "tai42/a": [_published_row("1.0.0")],
        "tai42/b": [_published_row("1.0.0")],
    }

    report = (await h.installer().upgrade_all()).results

    assert [entry["outcome"] for entry in report] == ["up-to-date", "up-to-date"]
    # ONE acquire/release pair wraps the whole batch — never per ref.
    assert h.events.count("lock:acquire") == 1
    assert h.events.count("lock:release") == 1
    assert h.events[0] == "lock:acquire"
    assert h.events[-1] == "lock:release"


async def test_upgrade_all_lock_held_elsewhere_refuses_before_any_read() -> None:
    h = Harness()
    h.fleet.held = True
    with pytest.raises(OperationInProgressError):
        await h.installer().upgrade_all()
    assert h.events == []  # no store/registry call behind a refused lock


async def test_upgrade_all_empty_store_is_an_empty_report() -> None:
    h = Harness()
    report = await h.installer().upgrade_all()
    assert report.results == []
    # No ref changed the config, so no reload ran and no decision is owed.
    assert report.roll is None


async def test_upgrade_all_row_carries_its_write_s_span_release_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # The upgraded ref's manifest write landed but its span release failed: that row names the
    # error; the ref that wrote nothing carries ``None``.
    import dataclasses

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    up = make_spec(name="up", package="pkg-up", provides=tool_provides("pkg.up"))
    current = make_spec(name="current", package="pkg-current", provides=tool_provides("pkg.current"))
    h = Harness()
    h.store.preload(up, version="1.0.0")
    h.store.preload(current, version="1.0.0")
    h.registry.versions_map = {
        "tai42/up": [_published_row("1.2.0"), _published_row("1.0.0")],
        "tai42/current": [_published_row("1.0.0")],
    }
    h.registry.resolved = make_resolved(make_spec(name="up", package="pkg-up"), version="1.2.0")
    original = h.svc.converge

    async def _converge(persisted: Any) -> Any:
        result = await original(persisted)
        return dataclasses.replace(result, span_release_error="OSError: the release failed")

    monkeypatch.setattr(h.svc, "converge", _converge)

    report = (await h.installer().upgrade_all()).results

    by_ref = {entry["ref"]: entry for entry in report}
    assert by_ref["tai42/up"]["outcome"] == "upgraded"
    assert by_ref["tai42/up"]["span_release_error"] == "OSError: the release failed"
    assert by_ref["tai42/current"]["span_release_error"] is None


def _upgrade_harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    # One installed ref with a newer compatible version.
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.1.0")
    up = make_spec(name="up", package="pkg-up", provides=tool_provides("pkg.up"))
    h = Harness()
    h.store.preload(up, version="1.0.0")
    h.registry.versions_map = {"tai42/up": [_published_row("1.2.0"), _published_row("1.0.0")]}
    h.registry.resolved = make_resolved(make_spec(name="up", package="pkg-up"), version="1.2.0")
    return h


async def test_an_update_unwind_keeps_a_manifest_edit_another_door_landed(monkeypatch: pytest.MonkeyPatch) -> None:
    # The forward write swapped the old spec's tool for the new one; another door adds its own
    # tool before the forward reload fails, and the update unwinds.
    h = _upgrade_harness(monkeypatch)
    h.cm._manifest = {"tools": [{"title": "pkg.up", "module": "pkg.up"}]}
    kept = {"title": "kept", "module": "kept_mod"}
    another_door_writes_and_the_reload_fails(h, kept)

    report = (await h.installer().upgrade_all()).results

    assert report[0]["outcome"] == "failed"
    assert h.cm._manifest == {"tools": [{"title": "pkg.up", "module": "pkg.up"}, kept]}


def _released_with(error: str) -> Any:
    import dataclasses

    return lambda result: dataclasses.replace(result, span_release_error=error)


def _propagation_fails(error: str, release_error: str | None) -> Any:
    def _raise(result: Any) -> Any:
        raise FleetBroadcastError("reload_config", result.fleet, RuntimeError(error), span_release_error=release_error)

    return _raise


def _on_each_landed_change(monkeypatch: pytest.MonkeyPatch, h: Harness, *outcomes: Any) -> None:
    # The forward swap is the first convergence and the unwind's reversal the second; each
    # outcome maps that write's landed result (or raises), in that order.
    original = h.svc.converge
    pending = list(outcomes)

    async def _converge(persisted: Any) -> Any:
        result = await original(persisted)
        return pending.pop(0)(result)

    monkeypatch.setattr(h.svc, "converge", _converge)


async def test_upgrade_all_failed_row_carries_the_restore_release_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # The forward write released, then its propagation failed; only the unwind's reversal write
    # failed its span release.
    h = _upgrade_harness(monkeypatch)
    _on_each_landed_change(
        monkeypatch, h, _propagation_fails("reload failed", None), _released_with("OSError: restore release failed")
    )

    report = (await h.installer().upgrade_all()).results

    assert len(h.svc.writes) == 2
    assert report[0]["outcome"] == "failed"
    assert report[0]["span_release_error"] == "OSError: restore release failed"


async def test_upgrade_all_failed_row_carries_a_forward_fleet_broadcast_error_s_release_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The forward write landed, failed its span release, then its propagation raised
    # FleetBroadcastError; the unwind's reversal write landed and failed its release too.
    h = _upgrade_harness(monkeypatch)
    _on_each_landed_change(
        monkeypatch,
        h,
        _propagation_fails("reload failed", "OSError: forward release failed"),
        _released_with("OSError: restore release failed"),
    )

    report = (await h.installer().upgrade_all()).results

    assert len(h.svc.writes) == 2
    assert report == [
        {
            "ref": "tai42/up",
            "outcome": "failed",
            "detail": "reload_config: change persisted but fleet propagation failed — reload failed",
            "span_release_error": "OSError: forward release failed; OSError: restore release failed",
        }
    ]


async def test_upgrade_all_failed_unwind_row_carries_both_writes_release_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The forward write's propagation raised FleetBroadcastError, and so did the unwind's reversal
    # write: both landed with a failed span release, and the escalated failure's row names both.
    h = _upgrade_harness(monkeypatch)
    _on_each_landed_change(
        monkeypatch,
        h,
        _propagation_fails("reload failed", "OSError: forward"),
        _propagation_fails("restore reload failed", "OSError: restore"),
    )

    report = (await h.installer().upgrade_all()).results

    assert len(h.svc.writes) == 2
    assert report[0]["outcome"] == "failed"
    assert "the unwind then also failed" in report[0]["detail"]
    assert report[0]["span_release_error"] == "OSError: forward; OSError: restore"


async def test_upgrade_all_tells_why_a_plugin_s_package_install_failed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    h = _upgrade_harness(monkeypatch)
    output = "collecting sources\n" + "building\n" * 1000 + "error: command 'gcc' failed: No such file\n"

    async def failing(args: list[str], /, *, env: Any = None) -> str:
        raise PipFailedError(args, 1, output)

    h.pip = cast(Any, failing)

    (row,) = (await h.installer().upgrade_all()).results

    assert row["outcome"] == "failed"
    assert "exited with code 1" in row["detail"]
    assert row["detail"].endswith("error: command 'gcc' failed: No such file")
    assert "... (truncated) " in row["detail"]
    assert "collecting sources" not in row["detail"]
    # The log keeps the output whole.
    assert output in caplog.text


# -- update: a skill item's folders -------------------------------------------


def _notes_entry(version: str) -> dict[str, str]:
    return {"name": "notes", "version": version, "description": "Take notes"}


def _laid(text_by_path: dict[str, str]) -> dict[str, bytes]:
    return {path: text.encode("utf-8") for path, text in text_by_path.items()}


def _skill_installed_at(world: SkillWorld, version: str, *, provides: list[dict[str, Any]] | None = None) -> None:
    """Stage ``notes`` installed at ``version``: its folder, its entry and its row."""
    world.stage_installed(version)
    world.h.cm._manifest = {"skills": [_notes_entry(version)]}
    world.h.store.preload(skill_spec(version=version, provides=provides), version=version)


async def test_an_update_writes_the_new_version_s_folder_and_keeps_the_old_one(monkeypatch: pytest.MonkeyPatch) -> None:
    with skill_world(monkeypatch) as world:
        _skill_installed_at(world, "1.0.0")
        new = skill_spec(version="2.0.0")
        new_files = {"SKILL.md": "# Notes, second release\n", "scripts/helper.py": "print('notes 2')\n"}
        world.lay(new, {SKILL_FOLDER: new_files})
        world.h.registry.resolved = make_resolved(new)

        await world.h.installer().update("tai42/toolbox")

    assert world.stored(version_folder("2.0.0")) == _laid(new_files)
    assert world.stored_records(version_folder("2.0.0")) == dict.fromkeys(new_files, INSTALLED_SKILL_RECORD)
    assert world.stored(version_folder("1.0.0")) == _laid(NOTES_FILES)
    assert world.h.cm._manifest["skills"] == [_notes_entry("2.0.0")]


async def test_an_update_failing_after_a_dropped_item_s_delete_keeps_its_entry_and_row_and_lands_when_run_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        _skill_installed_at(world, "1.0.0", provides=[skill_item(), tool_item(module="skillpack.tools.x")])
        world.h.cm._manifest["tools"] = [{"title": "skillpack.tools.x", "module": "skillpack.tools.x"}]
        new = skill_spec(version="2.0.0", provides=[tool_item(module="skillpack.tools.x")])
        world.lay(new, {})
        world.h.registry.resolved = make_resolved(new)
        world.h.svc.fail_persist_on = {0}

        with pytest.raises(RuntimeError, match="manifest persist failed"):
            await world.h.installer().update("tai42/toolbox")
        assert world.stored(installed_skill_item_folder("notes")) == {}
        assert world.h.cm._manifest["skills"] == [_notes_entry("1.0.0")]
        assert world.h.store.rows["tai42/toolbox"].version == "1.0.0"
        assert layer_inputs(world.h) is None

        await world.h.installer().update("tai42/toolbox")

    assert world.records.records == {}
    assert world.h.cm._manifest.get("skills", []) == []
    assert world.h.store.rows["tai42/toolbox"].version == "2.0.0"


async def test_an_update_a_holder_refuses_the_dropped_item_s_delete_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        _skill_installed_at(world, "1.0.0", provides=[skill_item(), tool_item(module="skillpack.tools.x")])
        held = f"{version_folder('1.0.0')}/scripts/helper.py"
        head = world.hold(monkeypatch, held)
        new = skill_spec(version="2.0.0", provides=[tool_item(module="skillpack.tools.x")])
        world.h.registry.resolved = make_resolved(new)

        with bound_caller(monkeypatch, admin=True), pytest.raises(ConflictError) as refused:
            await world.h.installer().update("tai42/toolbox")

    assert refused.value.message == f"{head} — held by:\n- hook 'h' names {held!r}\nremove those references first"
    assert [holder["name"] for holder in cast("list[dict[str, Any]]", refused.value.extra["holders"])] == ["h"]
    assert world.stored(version_folder("1.0.0")) == _laid(NOTES_FILES)
    assert world.h.svc.writes == []
    assert world.h.store.rows["tai42/toolbox"].version == "1.0.0"
    assert_no_pip(world.h)


async def test_upgrade_all_reports_a_held_dropped_item_as_the_update_s_refusal_in_the_caller_s_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with skill_world(monkeypatch) as world:
        _skill_installed_at(world, "1.0.0", provides=[skill_item(), tool_item(module="skillpack.tools.x")])
        world.hold(monkeypatch, f"{version_folder('1.0.0')}/scripts/helper.py")
        registered_records(monkeypatch, {"hooks": {"h": FixtureRecord(owner="someone-else")}})
        new = skill_spec(version="2.0.0", provides=[tool_item(module="skillpack.tools.x")])
        world.h.registry.resolved = make_resolved(new)
        world.h.registry.versions_map = {"tai42/toolbox": [_published_row("2.0.0"), _published_row("1.0.0")]}

        with bound_caller(monkeypatch, admin=True):
            with pytest.raises(ConflictError) as refused:
                await world.h.installer().update("tai42/toolbox")
            report = (await world.h.installer().upgrade_all()).results

    assert [(row["ref"], row["outcome"]) for row in report] == [("tai42/toolbox", "failed")]
    assert report[0]["detail"] == refused.value.message
    assert "- hook: 1 you may not read" in refused.value.message
    assert "hook 'h'" not in refused.value.message
    assert world.h.store.rows["tai42/toolbox"].version == "1.0.0"


def _no_storage_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)


def _no_stored_file_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ownership_module, "_choice", ownership_module._Choice(None))


@pytest.mark.parametrize(
    ("unset", "refused", "refusal"),
    [
        (_no_storage_provider, NoStorageProviderError, r"^storage needs a storage-provider plugin$"),
        (_no_stored_file_store, NotSupportedError, r"^the stored file store is not configured: set TAI_DATABASE_"),
    ],
    ids=["no-storage-provider", "no-stored-file-store"],
)
async def test_an_update_adding_a_skill_item_where_no_stored_files_are_kept_refuses_before_pip(
    monkeypatch: pytest.MonkeyPatch, unset: Any, refused: type[Exception], refusal: str
) -> None:
    with skill_world(monkeypatch) as world:
        tools_only = [tool_item(module="skillpack.tools.x")]
        world.h.cm._manifest = {"tools": [{"title": "skillpack.tools.x", "module": "skillpack.tools.x"}]}
        world.h.store.preload(skill_spec(version="1.0.0", provides=tools_only), version="1.0.0")
        world.h.registry.resolved = make_resolved(skill_spec(version="2.0.0", provides=[skill_item(), *tools_only]))
        unset(monkeypatch)

        with pytest.raises(refused, match=refusal):
            await world.h.installer().update("tai42/toolbox")
        with pytest.raises(refused, match=refusal):
            await world.h.installer().preview("tai42/toolbox")

    assert_no_pip(world.h)
    assert world.h.svc.writes == []
    assert world.h.store.rows["tai42/toolbox"].version == "1.0.0"


async def test_a_rollback_writes_its_version_s_folder_again(monkeypatch: pytest.MonkeyPatch) -> None:
    with skill_world(monkeypatch) as world:
        world.stage_installed("1.0.0", {"SKILL.md": "# Notes, edited since\n"})
        _skill_installed_at(world, "2.0.0")
        old = skill_spec(version="1.0.0")
        world.lay(old)
        world.h.registry.resolved = make_resolved(old)

        await world.h.installer().update("tai42/toolbox", "1.0.0")

    assert world.stored(version_folder("1.0.0")) == _laid(NOTES_FILES)
    assert world.stored(version_folder("2.0.0")) == _laid(NOTES_FILES)
    assert world.h.cm._manifest["skills"] == [_notes_entry("1.0.0")]
