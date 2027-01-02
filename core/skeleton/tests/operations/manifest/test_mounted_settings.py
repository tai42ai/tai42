"""The tool-filter and settings doors on a connector's mounted server: what each stores and refuses, who re-mounts."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.manifest import MCPServerOwnSettings
from tai42_contract.presets import PresetBody
from tai42_contract.responses import ApplyResponse

from tai42_skeleton.app.instance import app
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.manifest import runtime as runtime_ops
from tai42_skeleton.operations.manifest import sections as section_ops
from tai42_skeleton.settings.env_secret_marks import SECRET_MARKS_ENV_VAR

from ..._fakes.mcp_surface import remove_every_surface_tool
from ..._fakes.mounted_deployment import CONNECTOR_CHANGED, MountedDeployment, deployment
from ..._fakes.owned_records import FixtureRecord, registered_records
from ...connectors.custom._records import custom_record

pytestmark = pytest.mark.usefixtures("admin_caller", deployment.__name__)


def _bound() -> set[str]:
    return set(app._mcp_bound_tools["acme"])


async def test_a_pick_is_stored_by_the_servers_own_names_and_bound_on_every_worker(
    deployment: MountedDeployment,
) -> None:
    deployment.settings = deployment.settings.model_copy(update={"extensions": {"send": [["plainwrap"]]}})

    async with deployment.serving():
        assert _bound() == {"acme__send", "acme__send_plainwrap", "acme__read_all", "acme__drop"}

        answer = await section_ops.set_mcp_tool_filter("acme", [], ["acme__read_all", "acme__gone"])

        assert _bound() == {"acme__send", "acme__send_plainwrap", "acme__drop"}
        read = await runtime_ops.list_mcp_advertised_tools("acme")
    assert (read["exclude"], read["unadvertised"]) == (["acme__read_all", "acme__gone"], ["acme__gone"])
    (stored,) = deployment.writes
    assert (stored.include, stored.exclude) == ([], ["Read-All", "gone"])
    assert stored.extensions == {"send": [["plainwrap"]]}
    assert deployment.store.persisted == []
    assert [published[0] for published in deployment.bus.publish_calls] == [CONNECTOR_CHANGED]
    assert ApplyResponse.model_validate(answer).status == "ok"


async def test_the_settings_are_read_and_stored_inside_the_config_write_span(deployment: MountedDeployment) -> None:
    async with deployment.serving():
        deployment.store.events.clear()
        await section_ops.set_mcp_tool_filter("acme", ["acme__send"], [])

    events = deployment.store.events
    assert events[0] == "exclusive_write:enter"
    assert events[-2:] == ["write_settings", "exclusive_write:exit"]


async def test_unpicking_a_tool_in_use_is_refused_naming_the_connector_and_the_holders(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment.presets = {"notify": PresetBody(base_tool="acme__send", description="d", fixed_kwargs={}, extensions=[])}
    shared = FixtureRecord(owner="maker", visibility="shared", shared_with="*")

    async with deployment.serving():
        registered_records(monkeypatch, {"presets": {"notify": shared}})
        with pytest.raises(ConflictError) as refused:
            await section_ops.set_mcp_tool_filter("acme", ["acme__read_all"], [])

    assert refused.value.message == "Acme: acme__send is used by:\n- preset 'notify' has base tool 'acme__send'"
    assert (deployment.writes, deployment.bus.publish_calls) == ([], [])


async def test_unpicking_a_tool_the_settings_extend_is_refused(deployment: MountedDeployment) -> None:
    deployment.settings = deployment.settings.model_copy(update={"extensions": {"send": [["plainwrap"]]}})

    async with deployment.serving():
        with pytest.raises(ConflictError, match="tool-extensions map entry for 'acme__send'"):
            await section_ops.set_mcp_tool_filter("acme", [], ["acme__send"])

    assert deployment.writes == []


async def test_unpicking_a_tool_names_a_preset_on_a_branch_this_worker_has_not_bound(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_branch = PresetBody(base_tool="acme__send_plainwrap", description="d", fixed_kwargs={}, extensions=[])
    shared = FixtureRecord(owner="maker", visibility="shared", shared_with="*")

    async with deployment.serving():
        deployment.settings = deployment.settings.model_copy(update={"extensions": {"send": [["plainwrap"]]}})
        deployment.presets = {"notify": on_branch}
        registered_records(monkeypatch, {"presets": {"notify": shared}})
        with pytest.raises(ConflictError, match="preset 'notify' has base tool 'acme__send_plainwrap'"):
            await section_ops.set_mcp_tool_filter("acme", [], ["acme__send"])

    assert deployment.writes == []


async def test_a_manifest_that_extends_the_servers_tool_is_stored_and_starts(deployment: MountedDeployment) -> None:
    async with deployment.serving():
        served = app.admin.live_manifest_typed.model_dump(mode="json", include={"connectors", "extensions_modules"})
        document = {**served, "api_tools": {"extensions": {"acme__send": [["plainwrap"]]}}}
        await ConfigService.from_app().persist_change(lambda stored: stored.update(document))
    assert deployment.store.manifest == document

    await remove_every_surface_tool()
    async with app.app_context(Manifest.model_validate(document)):
        assert "acme__send" in _bound()


async def test_unpicking_a_tool_a_marker_names_is_refused_while_it_is_in_use(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PICKED", "send")
    deployment.settings = deployment.settings.model_copy(update={"include": ["!ENV ${PICKED}"]})
    deployment.presets = {"notify": PresetBody(base_tool="acme__send", description="d", fixed_kwargs={}, extensions=[])}

    async with deployment.serving():
        assert _bound() == {"acme__send"}
        shared = FixtureRecord(owner="maker", visibility="shared", shared_with="*")
        registered_records(monkeypatch, {"presets": {"notify": shared}})
        with pytest.raises(ConflictError, match="acme__send is used by"):
            await section_ops.set_mcp_tool_filter("acme", ["acme__read_all"], [])

    assert deployment.writes == []


@pytest.mark.parametrize("held_by", ["a marker of the manifest", "a variable marked secret"])
async def test_a_secret_in_a_pick_is_refused_without_its_value(deployment: MountedDeployment, held_by: str) -> None:
    deployment.store.env = {"ACME_KEY": "kept4nobody"}
    if held_by == "a marker of the manifest":
        deployment.store.manifest = {
            "mcp": [{"title": "svc", "config": {"url": "http://x", "headers": {"X-Key": "!ENV ${ACME_KEY}"}}}]
        }
    else:
        deployment.store.env[SECRET_MARKS_ENV_VAR] = "ACME_KEY"

    async with deployment.serving():
        with pytest.raises(BadRequestError) as refused:
            await section_ops.set_mcp_tool_filter("acme", [], ["kept4nobody"])

    assert "exclude[0] would store in plain text the value of ACME_KEY" in str(refused.value)
    assert "kept4nobody" not in str(refused.value)
    assert deployment.writes == []


async def test_a_custom_connectors_server_is_unknown_to_everyone_its_maker_among_them(
    deployment: MountedDeployment,
) -> None:
    by_url = {"type": "mcp-url", "definition": {"url": "https://relay.example/mcp"}, "credential": {"kind": "none"}}
    deployment.hold_custom(custom_record(**by_url, owner="admin"))

    async with deployment.serving():
        with pytest.raises(NotFoundError, match="unknown mcp entry title: 'relay_0a1b2c3d'"):
            await section_ops.set_mcp_tool_filter("relay_0a1b2c3d", ["relay__send"], [])

    assert deployment.writes == []


def _own_values(settings: MountedServerSettings) -> dict[str, float | None]:
    return settings.model_dump(include=set(MCPServerOwnSettings.model_fields))


async def test_the_servers_own_values_are_stored_beside_its_pick_and_its_extensions(
    deployment: MountedDeployment,
) -> None:
    held = {"exclude": ["drop"], "extensions": {"send": [["plainwrap"]]}}
    deployment.settings = deployment.settings.model_copy(update=held)
    own = {"call_timeout_seconds": 600.0, "probe_timeout_seconds": 9.0, "schema_max_depth": 8}

    async with deployment.serving():
        await section_ops.set_mcp_server_settings("acme", **own)
        read = await runtime_ops.list_mcp_advertised_tools("acme")
        assert app._mounted_servers["acme"].config.model_dump(include=set(own)) == own

        await section_ops.set_mcp_tool_filter("acme", [], [])
        await section_ops.set_mcp_server_settings("acme", schema_max_depth=8)

    set_all, picked, set_one = deployment.writes
    assert (_own_values(set_all), {field: read[field] for field in own}) == (own, own)
    assert (set_all.exclude, set_all.extensions) == (held["exclude"], held["extensions"])
    assert (_own_values(picked), picked.exclude) == (own, [])
    assert _own_values(set_one) == {"call_timeout_seconds": None, "probe_timeout_seconds": None, "schema_max_depth": 8}
    assert deployment.store.persisted == []
    assert [published[0] for published in deployment.bus.publish_calls] == [CONNECTOR_CHANGED] * 3


@pytest.mark.parametrize("owner", ["admin", "maker"])
async def test_a_custom_connectors_server_takes_own_values_of_a_caller_who_reaches_it(
    deployment: MountedDeployment, owner: str
) -> None:
    by_url = {"type": "mcp-url", "definition": {"url": "https://relay.example/mcp"}, "credential": {"kind": "none"}}
    deployment.hold_custom(custom_record(**by_url, owner=owner))

    async with deployment.serving():
        if owner == "admin":
            await section_ops.set_mcp_server_settings("relay_0a1b2c3d", call_timeout_seconds=600)
        else:
            with pytest.raises(NotFoundError, match="unknown mcp entry title: 'relay_0a1b2c3d'"):
                await section_ops.set_mcp_server_settings("relay_0a1b2c3d", call_timeout_seconds=600)

    assert [write.call_timeout_seconds for write in deployment.writes] == ([600] if owner == "admin" else [])


async def test_a_stored_pick_whose_re_mount_fails_here_still_reaches_the_fleet(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(_connector_id: str) -> list[dict[str, Any]]:
        raise RuntimeError("no bind")

    async with deployment.serving():
        monkeypatch.setattr(app, "_remount_connector", fails)
        with pytest.raises(FleetBroadcastError, match="no bind"):
            await section_ops.set_mcp_tool_filter("acme", ["acme__send"], [])

    assert deployment.settings.include == ["send"]
    assert [published[0] for published in deployment.bus.publish_calls] == [CONNECTOR_CHANGED]
