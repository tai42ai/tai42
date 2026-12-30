"""The tool-extension doors on a tool of a connector's mounted server: what they store, answer and refuse."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.app.responses import ApplyResponse

from tai42_skeleton.app.instance import app
from tai42_skeleton.app.lifecycle import component_import
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations import tool_extensions as ops
from tai42_skeleton.operations.response_models.tool_extensions import ToolExtensionCombosModified

from .._fakes.mounted_deployment import CONNECTOR_CHANGED, MountedDeployment, deployment
from .._fakes.ownership_check import every_role_reads_every_feature
from ..connectors.custom._records import custom_record

pytestmark = pytest.mark.usefixtures("admin_caller", deployment.__name__)

_LABELLED = {"name": "labelled", "config": {"label": "ok"}}
_MARKED = {"name": "labelled", "config": {"label": "!ENV ${EXT_TOKEN}"}}


_RELAY = "relay_0a1b2c3d"
_BY_URL = {"type": "mcp-url", "definition": {"url": "https://relay.example/mcp"}, "credential": {"kind": "none"}}


def _member(principal: str) -> CallerIdentity:
    return CallerIdentity(
        user_id=principal, principal=principal, is_admin=False, principal_is_admin=False, key_fingerprint=""
    )


def _administrator(principal: str) -> CallerIdentity:
    return replace(_member(principal), is_admin=True, principal_is_admin=True)


def _bound() -> set[str]:
    return set(app._mcp_bound_tools["acme"])


def _store(deployment: MountedDeployment, **fields: Any) -> None:
    deployment.settings = deployment.settings.model_copy(update=fields)


async def _write_each_way(name: str, combo: list[Any]) -> list[str]:
    """The refusal of ``combo`` on ``name`` at each door that writes one."""
    refusals = []
    for write in (ops.set_tool_extensions(name, [combo]), ops.modify_tool_extension_combos(name, add=[combo])):
        with pytest.raises(BadRequestError) as refused:
            await write
        refusals.append(refused.value.message)
    return refusals


async def test_the_combos_are_stored_by_the_servers_own_name_and_bound_on_every_worker(
    deployment: MountedDeployment,
) -> None:
    _store(deployment, exclude=["drop"], extensions={"send": [["plainwrap"]]})

    async with deployment.serving():
        answer = await ops.set_tool_extensions("acme__read_all", [["plainwrap"]])

        assert _bound() == {"acme__send", "acme__send_plainwrap", "acme__read_all", "acme__read_all_plainwrap"}
        assert (await ops.get_tool_extensions("acme__read_all"))["combos"] == [["plainwrap"]]
        (stored,) = deployment.writes
        assert stored.extensions == {"send": [["plainwrap"]], "Read-All": [["plainwrap"]]}
        assert stored.exclude == ["drop"]
        assert deployment.store.persisted == []
        assert [published[0] for published in deployment.bus.publish_calls] == [CONNECTOR_CHANGED]
        assert ApplyResponse.model_validate(answer).status == "ok"

        await ops.set_tool_extensions("acme__read_all", [])
        assert deployment.settings.extensions == {"send": [["plainwrap"]]}
        assert (await ops.get_tool_extensions("acme__read_all"))["combos"] == []


async def test_a_combo_edit_merges_over_the_combos_stored_now(deployment: MountedDeployment) -> None:
    async with deployment.serving():
        _store(deployment, extensions={"send": [["plainwrap"]]})
        added = await ops.modify_tool_extension_combos("acme__send", add=[[_LABELLED]])

        assert ToolExtensionCombosModified.model_validate(added).combos == [["plainwrap"], [_LABELLED]]
        assert added["span_release_error"] is None
        assert deployment.settings.extensions == {"send": [["plainwrap"], [_LABELLED]]}

        with pytest.raises(BadRequestError, match="is already attached"):
            await ops.modify_tool_extension_combos("acme__send", add=[["plainwrap"]])
        with pytest.raises(NotFoundError, match="is not attached"):
            await ops.modify_tool_extension_combos("acme__send", remove=[["relaywrap"]])

        removed = await ops.modify_tool_extension_combos("acme__send", remove=[["plainwrap"], [_LABELLED]])
        assert removed["combos"] == []
        assert deployment.settings.extensions == {}


async def test_a_write_replaces_the_combos_stored_under_another_own_name_served_the_same(
    deployment: MountedDeployment,
) -> None:
    _store(deployment, extensions={"read_all": [["plainwrap"]]})

    async with deployment.serving():
        added = await ops.modify_tool_extension_combos("acme__read_all", add=[["relaywrap"]])

    assert added["combos"] == [["plainwrap"], ["relaywrap"]]
    assert deployment.settings.extensions == {"Read-All": [["plainwrap"], ["relaywrap"]]}


@pytest.mark.parametrize(
    ("combo", "refusal"),
    [
        (["nothere"], "unknown extension(s): nothere"),
        ([{"name": "labelled", "config": {}}], "extensions[acme__send][0]: extension 'labelled' on tool 'acme__send'"),
        ([{"name": "refusing", "config": {"label": "x"}}], "extensions[acme__send][0]: extension 'refusing'"),
        ([{"name": "labelled", "config": {"label": "!ENV ${EXT_UNSET}"}}], "EXT_UNSET (at /extensions/send/0/0/config"),
    ],
)
async def test_a_combo_that_would_not_bind_is_refused_and_nothing_is_stored(
    deployment: MountedDeployment, combo: list[Any], refusal: str
) -> None:
    async with deployment.serving():
        for text in await _write_each_way("acme__send", combo):
            assert refusal in text

    assert (deployment.writes, deployment.bus.publish_calls) == ([], [])


async def test_two_combos_making_different_branches_of_one_name_are_refused(deployment: MountedDeployment) -> None:
    _store(deployment, extensions={"send": [[_LABELLED]]})
    other = {"name": "labelled", "config": {"label": "other"}}

    async with deployment.serving():
        with pytest.raises(BadRequestError, match="two extension combos make its branch 'acme__send_labelled'"):
            await ops.modify_tool_extension_combos("acme__send", add=[[other]])

    assert deployment.writes == []


async def test_the_settings_are_checked_with_their_markers_resolved(deployment: MountedDeployment) -> None:
    deployment.store.env = {"EXT_TOKEN": "x"}

    async with deployment.serving():
        marked = {"name": "refusing", "config": {"label": "!ENV ${EXT_TOKEN}"}}
        for text in await _write_each_way("acme__send", [marked]):
            assert "bad label" in text

    assert deployment.writes == []


async def test_a_marker_is_stored_and_served_as_written_and_its_value_never_is(deployment: MountedDeployment) -> None:
    deployment.store.env = {"EXT_TOKEN": "kept4nobody"}
    resolved = {"name": "labelled", "config": {"label": "kept4nobody"}}

    async with deployment.serving():
        await ops.set_tool_extensions("acme__send", [[_MARKED]])
        assert (await ops.get_tool_extensions("acme__send"))["combos"] == [[_MARKED]]

        edited = await ops.modify_tool_extension_combos("acme__send", remove=[[_MARKED]], add=[[resolved]])
        assert edited["combos"] == [[_MARKED]]
        assert deployment.settings.extensions == {"send": [[_MARKED]]}

        with pytest.raises(BadRequestError, match="would store in plain text the value of EXT_TOKEN") as refused:
            await ops.set_tool_extensions("acme__drop", [[resolved]])

    assert "kept4nobody" not in refused.value.message
    assert deployment.settings.extensions == {"send": [[_MARKED]]}


async def test_a_typed_marker_is_bound_by_its_value_and_answered_as_written(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment.store.env = {"EXT_N": "4217"}
    monkeypatch.setenv("EXT_N", "4217")
    marked = {"name": "labelled_n", "config": {"n": "!ENV tag:yaml.org,2002:int ${EXT_N}"}}

    async with deployment.serving():
        await ops.set_tool_extensions("acme__send", [[marked]])

        assert app._failed_mcps == {}
        assert "acme__send_labelled_n" in _bound()
        assert (await ops.get_tool_extensions("acme__send"))["combos"] == [[marked]]
        edited = await ops.modify_tool_extension_combos("acme__send", add=[["plainwrap"]])
        assert edited["combos"] == [[marked], ["plainwrap"]]

    assert deployment.settings.extensions == {"send": [[marked], ["plainwrap"]]}


async def test_a_value_the_settings_do_not_take_is_refused_without_it(
    deployment: MountedDeployment,
) -> None:
    deployment.store.env = {"EXT_N": "4217"}
    marked = {"name": "!ENV tag:yaml.org,2002:int ${EXT_N}", "config": {}}

    async with deployment.serving():
        _store(deployment, extensions={"drop": [[marked]]})
        with pytest.raises(BadRequestError) as refused:
            await ops.set_tool_extensions("acme__send", [["plainwrap"]])

    assert "4217" not in str(refused.value)
    assert deployment.writes == []


async def test_a_tool_its_own_extensions_keep_from_binding_can_be_cleared(deployment: MountedDeployment) -> None:
    deployment.listed = ["send_plainwrap", "send"]
    _store(deployment, extensions={"send": [["plainwrap"]]})

    async with deployment.serving():
        assert _bound() == {"acme__send_plainwrap"}
        await ops.set_tool_extensions("acme__send", [])
        assert _bound() == {"acme__send_plainwrap", "acme__send"}


async def test_a_branch_of_a_mounted_tool_takes_no_extensions(deployment: MountedDeployment) -> None:
    _store(deployment, extensions={"send": [["plainwrap"]]})

    async with deployment.serving():
        with pytest.raises(BadRequestError, match="is not currently provided by any config"):
            await ops.set_tool_extensions("acme__send_plainwrap", [["relaywrap"]])


async def test_a_mapping_left_in_the_manifest_too_is_a_conflict(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with deployment.serving():
        monkeypatch.setitem(ops._live_manifest().api_tools.extensions, "acme__send", [["plainwrap"]])
        with pytest.raises(ConflictError, match=r"also mapped by other config\(s\) \(api_tools\)"):
            await ops.set_tool_extensions("acme__send", [["plainwrap"]])

    assert deployment.writes == []


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
async def test_the_maker_extends_the_tools_of_their_custom_connector(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    every_role_reads_every_feature(monkeypatch)
    deployment.hold_custom(custom_record(**_BY_URL, enabled=enabled))

    async with deployment.serving():
        with execution_identity_scope(_member("alice")):
            await ops.set_tool_extensions("relay__read_all", [["plainwrap"]])
            added = await ops.modify_tool_extension_combos("relay__send", add=[["relaywrap"]])

        assert added["combos"] == [["relaywrap"]]
        assert {"relay__read_all_plainwrap", "relay__send_relaywrap"} <= set(app._mcp_bound_tools[_RELAY])

    assert deployment.settings.connector_id == _RELAY
    assert deployment.settings.extensions == {"Read-All": [["plainwrap"]], "send": [["relaywrap"]]}
    assert [published[0]["connector_id"] for published in deployment.bus.publish_calls] == [_RELAY, _RELAY]


async def test_one_a_custom_connector_is_shared_with_reads_the_combos_and_writes_none(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)
    deployment.hold_custom(custom_record(**_BY_URL, visibility="shared", shared_with="*"))
    _store(deployment, extensions={"send": [["plainwrap"]]})

    async with deployment.serving():
        for caller in (_member("bob"), _administrator("root")):
            with execution_identity_scope(caller):
                assert (await ops.get_tool_extensions("relay__send"))["combos"] == [["plainwrap"]]
                for write in (
                    ops.set_tool_extensions("relay__send", []),
                    ops.modify_tool_extension_combos("relay__send", remove=[["plainwrap"]]),
                ):
                    with pytest.raises(NotFoundError, match=f"^connector {_RELAY} is not yours"):
                        await write

    assert (deployment.writes, deployment.bus.publish_calls) == ([], [])


async def test_a_custom_connector_out_of_the_callers_reach_is_not_there_at_every_door(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)
    deployment.hold_custom(custom_record(**_BY_URL))

    async with deployment.serving():
        with execution_identity_scope(_administrator("root")):
            for call in (
                ops.get_tool_extensions("relay__send"),
                ops.modify_tool_extension_combos("relay__send", add=[["plainwrap"]]),
            ):
                with pytest.raises(NotFoundError, match=r"^tool 'relay__send' is not a registered tool$"):
                    await call
            with pytest.raises(NotFoundError, match=f"^connector {_RELAY} is not yours"):
                await ops.set_tool_extensions("relay__send", [["plainwrap"]])

    assert deployment.writes == []


async def test_a_server_gone_before_the_write_is_refused(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none_left(_connector_id: str | None = None) -> dict[str, Any]:
        return {}

    async with deployment.serving():
        with monkeypatch.context() as patched:
            patched.setattr(component_import, "read_mounted_servers", none_left)
            with pytest.raises(BadRequestError, match="is no longer mounted"):
                await ops.set_tool_extensions("acme__send", [["plainwrap"]])

    assert deployment.writes == []
