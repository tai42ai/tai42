"""A preset as an owned record: the owner stamped at create, the owner's writes, the share act, the reach, the use."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.ownership import OwnerUnboundError, RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetOwnership
from tai42_contract.tools import ReferenceHolder
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.app import instance
from tai42_skeleton.operations import BadRequestError, ConflictError, NotFoundError, OperationFailedError
from tai42_skeleton.operations import caller_view as caller_view_module
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations import tool_runs as tool_runs_ops
from tai42_skeleton.operations import tools as tool_ops
from tai42_skeleton.operations.presets import ownership as preset_ownership
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.routers.tool_runs_settings import ToolRunsSettings
from tai42_skeleton.tools.binding.errors import UnreachedToolError

from ..._coroutine_running import run_within
from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.live_principals import every_owner_live
from ..._fakes.ownership_check import set_ownership_gate
from ..._fakes.preset_ownership import store_preset_body
from ..._fakes.tool_runs_redis import FakeRedis
from .conftest import _create, _manifest


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on; every role reads presets; every owner's standing reads live."""

    async def _readable(tags: Any) -> frozenset[str]:
        return frozenset(tags)

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(check_module, "readable_feature_tags", _readable)
    monkeypatch.setattr(caller_view_module, "readable_feature_tags", _readable)
    every_owner_live(monkeypatch)


async def _as(principal: str, act: Callable[[], Awaitable[Any]]) -> Any:
    with bound_caller_identity(principal):
        return await act()


async def _listed(principal: str) -> list[str]:
    return [row["name"] for row in await _as(principal, preset_ops.list_presets)]


async def _ownership(name: str) -> PresetOwnership:
    return await instance.app.presets.store.preset_ownership(name)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_create_is_owned_by_the_acting_principal_private_and_enabled() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        ownership = await _ownership("p")
        assert (ownership.owner, ownership.visibility, ownership.shared_with, ownership.enabled) == (
            "alice",
            "private",
            None,
            True,
        )
        (row,) = await _as("alice", preset_ops.list_presets)
        assert (row["owner"], row["visibility"], row["enabled"]) == ("alice", "private", True)
        assert (await _as("alice", lambda: preset_ops.get_preset("p")))["owner"] == "alice"

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_create_with_no_acting_principal_is_refused_and_stores_nothing() -> None:
    async def body() -> None:
        with pytest.raises(OwnerUnboundError, match=r"^a record of kind preset has no owner"):
            await _create("p")
        assert await instance.app.presets.store.list_preset_ownership() == []

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_private_preset_is_out_of_another_principal_s_reach_for_every_act() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        assert await _listed("bob") == []
        refused = [
            lambda: preset_ops.get_preset("p"),
            lambda: preset_ops.list_versions("p"),
            lambda: preset_ops.get_version("p", "1"),
            lambda: preset_ops.preset_referees("p", "delete"),
            lambda: preset_ops.save_version("p", description="new"),
            lambda: preset_ops.validate_version("p", description="new"),
            lambda: preset_ops.rollback_preset("p", 1),
            lambda: preset_ops.set_preset_version_tags("p", "1", ["x"]),
            lambda: preset_ops.rename_preset("p", "q"),
            lambda: preset_ops.delete_preset("p"),
            lambda: preset_ops.share_preset("p", "*"),
            lambda: preset_ops.unshare_preset("p"),
        ]
        for act in refused:
            with pytest.raises(RecordOutOfReachError, match=r"^preset p is not yours or does not exist$"):
                await _as("bob", act)
        assert (await _ownership("p")).visibility == "private"

    run_within(instance.app.app_context(_manifest()), body)


_CONFLICTED_DOORS: dict[str, Callable[[], Awaitable[Any]]] = {
    "rename": lambda: preset_ops.rename_preset("relay", "relay2"),
    "save version": lambda: preset_ops.save_version("relay", description="new"),
    "rollback": lambda: preset_ops.rollback_preset("relay", 1),
    "rename preview": lambda: preset_ops.preset_referees("relay", "rename"),
    "validate": lambda: preset_ops.validate_version(name="relay"),
}


@pytest.mark.parametrize("door", list(_CONFLICTED_DOORS))
@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_conflicted_record_is_out_of_another_principal_s_reach_and_delete_only_to_its_owner(door: str) -> None:
    async def body() -> None:
        await store_preset_body(
            "relay", "absent_base", ownership=PresetOwnership(owner="alice").model_dump(mode="json")
        )
        await instance.app.preset_manager.rehydrate()
        assert instance.app.preset_manager.is_quarantined("relay")
        act = _CONFLICTED_DOORS[door]

        with pytest.raises(RecordOutOfReachError, match=r"^preset relay is not yours or does not exist$"):
            await _as("bob", act)

        refusal = "preset 'relay' is conflicted: tool absent_base does not exist (deleted)"
        if door == "validate":
            assert await _as("alice", act) == {"valid": False, "error": refusal}
        else:
            with pytest.raises(ConflictError) as caught:
                await _as("alice", act)
            assert caught.value.message == refusal

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_share_lets_the_named_sharee_read_and_never_write_and_the_unshare_takes_it_back() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        shared = await _as("alice", lambda: preset_ops.share_preset("p", ["bob"]))
        assert (shared.visibility, shared.shared_with) == ("shared", ["bob"])
        assert await _listed("bob") == ["p"]
        assert await _listed("carol") == []
        assert (await _as("bob", lambda: preset_ops.get_preset("p")))["shared_with"] == ["bob"]
        with pytest.raises(RecordOutOfReachError):
            await _as("bob", lambda: preset_ops.save_version("p", description="new"))
        with pytest.raises(RecordOutOfReachError):
            await _as("bob", lambda: preset_ops.share_preset("p", "*"))

        unshared = await _as("alice", lambda: preset_ops.unshare_preset("p"))
        assert (unshared.visibility, unshared.shared_with) == ("private", None)
        assert await _listed("bob") == []

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_share_with_everyone_reaches_every_principal() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        await _as("alice", lambda: preset_ops.share_preset("p", "*"))
        assert await _listed("carol") == ["p"]

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_the_owner_s_writes_keep_the_ownership_record() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        await _as("alice", lambda: preset_ops.share_preset("p", ["bob"]))
        await _as("alice", lambda: preset_ops.save_version("p", description="second"))
        await _as("alice", lambda: preset_ops.rename_preset("p", "q"))
        ownership = await _ownership("q")
        assert (ownership.owner, ownership.shared_with) == ("alice", ["bob"])
        await _as("alice", lambda: preset_ops.delete_preset("q"))
        assert await _listed("alice") == []

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on", "door_context")
def test_a_disabled_preset_is_read_by_its_owner_alone_and_used_by_nobody() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        await _as("alice", lambda: preset_ops.share_preset("p", ["bob"]))
        disabled = (await _ownership("p")).model_copy(update={"enabled": False})
        await instance.app.presets.store.set_preset_ownership("p", disabled)

        assert (await _as("alice", lambda: preset_ops.get_preset("p")))["enabled"] is False
        assert await _listed("alice") == ["p"]
        assert await _listed("bob") == []
        with pytest.raises(RecordDisabledError, match=r"^preset p is disabled$"):
            await _as("bob", lambda: preset_ops.get_preset("p"))
        for principal in ("alice", "bob"):
            with pytest.raises(UnreachedToolError, match=r"^unknown tool: p$"):
                await _as(principal, lambda: tool_ops.run_tool("p", {"city": "Oslo"}))

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on", "door_context")
def test_a_preset_out_of_the_caller_s_view_is_refused_a_background_run_and_nothing_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRedis()
    settings = ToolRunsSettings()

    monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(tool_runs_ops, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(tool_runs_ops, "tool_runs_settings", lambda: settings)

    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        with pytest.raises(NotFoundError, match=r"^unknown tool: p$"):
            await _as("bob", lambda: tool_runs_ops.submit_run("p", {"city": "Oslo"}))
        disabled = (await _ownership("p")).model_copy(update={"enabled": False})
        await instance.app.presets.store.set_preset_ownership("p", disabled)
        with pytest.raises(NotFoundError, match=r"^unknown tool: p$"):
            await _as("alice", lambda: tool_runs_ops.submit_run("p", {"city": "Oslo"}))

        assert not tool_runs_ops._SUPERVISORS
        assert await _as("alice", lambda: tool_runs_ops.list_tool_runs("p")) == []

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on", "door_context")
def test_a_dispatch_of_a_private_preset_is_out_of_another_principal_s_reach_and_the_owner_s_use() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        await _as("alice", lambda: _create("s", "echo", extensions=[["exta"]]))
        with pytest.raises(UnreachedToolError, match=r"^unknown tool: p$"):
            await _as("bob", lambda: tool_ops.run_tool("p", {"city": "Oslo"}))
        await _as("alice", lambda: preset_ownership.assert_dispatch_usable("p"))
        # A dispatch of a preset's extension branch is a use of the preset.
        with pytest.raises(UnreachedToolError, match=r"^unknown tool: s_exta$"):
            await _as("bob", lambda: preset_ownership.assert_dispatch_usable("s_exta"))
        await _as("alice", lambda: preset_ownership.assert_dispatch_usable("s_exta"))
        # A tool that is no preset is no owned record: its dispatch asks nothing of the check.
        await _as("bob", lambda: preset_ownership.assert_dispatch_usable("weather"))

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_the_registration_lists_by_owner_and_writes_enabled() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        await _as("bob", lambda: _create("q"))
        registration = preset_ops.preset_registration()
        assert [row.name for row in await registration.list_by_owner("alice")] == ["p"]
        await registration.write_enabled("p", await _ownership("p"), False)
        assert (await _ownership("p")).enabled is False
        with pytest.raises(RecordOutOfReachError):
            await registration.write_enabled("absent", await _ownership("p"), False)

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_the_registration_removes_an_owner_s_presets_as_a_delete_does_and_leaves_the_others() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p", "echo", extensions=[["exta"]]))
        await _as("bob", lambda: _create("q"))
        # A holder keeps no preset whose owner's account ends.
        await _as("alice", lambda: _create("r", "plan_tool", fixed_kwargs={"plan": {"refs": ["p"]}}))
        let_go: list[str] = []

        async def cascade(tool: str) -> None:
            let_go.append(tool)

        instance.app.tools.register_delete_cascade(cascade)
        registration = preset_ops.preset_registration()
        assert (registration.share_route, registration.told, registration.label) == (
            "/api/presets/{name}/share",
            None,
            None,
        )
        assert registration.remove_with_owner is not None
        assert await registration.remove_with_owner("alice", ["p", "q", "absent"]) == ["p", "absent"]
        assert let_go == ["p", "p_exta"]
        assert [name for name, _ in await registration.records_named({"p", "q", "r"})] == ["q", "r"]
        assert not await instance.app.tools.has_tool("p")
        assert not await instance.app.tools.has_tool("p_exta")
        assert await instance.app.tools.has_tool("q")

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_the_registration_removes_a_conflicted_preset_with_its_owner() -> None:
    async def body() -> None:
        await store_preset_body(
            "relay", "absent_base", ownership=PresetOwnership(owner="alice").model_dump(mode="json")
        )
        await instance.app.preset_manager.rehydrate()
        remove = preset_ops.preset_registration().remove_with_owner
        assert remove is not None
        assert await remove("alice", ["relay"]) == ["relay"]
        assert not instance.app.preset_manager.is_quarantined("relay")
        assert await instance.app.presets.store.list_preset_ownership() == []

    run_within(instance.app.app_context(_manifest()), body)


# -- the cross-references and the holders over the caller's reach -------------------------------

_HIDDEN_COUNT = ReferenceHolder(
    kind="preset", tag="presets", name="presets", locator={"count": 1}, summary="preset: 1 you may not read"
)


async def _row(principal: str, name: str) -> dict[str, Any]:
    return next(row for row in await _as(principal, preset_ops.list_presets) if row["name"] == name)


async def _bob_shares_q_and_carol_composes_it_privately() -> None:
    """Bob's ``q`` shared with Alice and Carol; Carol's private ``carol-secret`` composes ``q``."""
    await _as("bob", lambda: _create("q"))
    await _as("bob", lambda: preset_ops.share_preset("q", ["alice", "carol"]))
    await store_preset_body(
        "carol-secret",
        "plan_tool",
        {"plan": {"refs": ["q"]}},
        ownership=PresetOwnership(owner="carol").model_dump(mode="json"),
    )


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_row_s_cross_references_name_only_presets_in_the_caller_s_reach() -> None:
    async def body() -> None:
        await _bob_shares_q_and_carol_composes_it_privately()
        assert (await _row("carol", "carol-secret"))["uses"] == ["q"]
        assert (await _row("carol", "q"))["used_by"] == ["carol-secret"]

        await _as("bob", lambda: preset_ops.share_preset("q", ["alice"]))
        for principal in ("alice", "bob"):
            listed = await _row(principal, "q")
            got = await _as(principal, lambda: preset_ops.get_preset("q"))
            assert (listed["uses"], listed["used_by"]) == (got["uses"], got["used_by"]) == ([], [])
            assert "carol-secret" not in repr(await _as(principal, preset_ops.list_presets)) + repr(got)
        mine = await _row("carol", "carol-secret")
        assert (mine["uses"], mine["used_by"]) == ([], [])
        assert (await _as("carol", lambda: preset_ops.get_preset("carol-secret")))["uses"] == []

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_create_names_the_preset_it_composes_and_is_refused_one_out_of_the_creator_s_reach() -> None:
    async def body() -> None:
        await _as("bob", lambda: _create("q"))
        await _as("bob", lambda: preset_ops.share_preset("q", ["carol"]))
        shared = await _as("carol", lambda: _create_composing("seen", "q"))
        await _as("bob", lambda: preset_ops.unshare_preset("q"))
        assert (shared["uses"], shared["used_by"]) == (["q"], [])
        with pytest.raises(BadRequestError, match=r"^composed tool 'q' is not a registered tool$"):
            await _as("carol", lambda: _create_composing("unseen", "q"))

    run_within(instance.app.app_context(_manifest()), body)


async def _create_composing(name: str, composed: str) -> dict[str, Any]:
    return await preset_ops.create_preset(
        name=name,
        base_tool="plan_tool",
        description="d",
        fixed_kwargs={"plan": {"refs": [composed]}},
        extensions=[],
        output_schema=None,
    )


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_holder_outside_the_caller_s_reach_refuses_the_rename_as_a_count_that_names_nothing() -> None:
    async def body() -> None:
        await _bob_shares_q_and_carol_composes_it_privately()
        await _as("bob", lambda: preset_ops.unshare_preset("q"))

        with pytest.raises(ConflictError) as caught:
            await _as("bob", lambda: preset_ops.rename_preset("q", "q2"))
        assert caught.value.message == (
            "preset 'q' cannot be renamed — held by:\n"
            "- preset: 1 you may not read\n"
            "ask their owners to update those references first"
        )
        assert caught.value.extra == {"holders": [_HIDDEN_COUNT.model_dump()]}
        preview = await _as("bob", lambda: preset_ops.preset_referees("q", "rename"))
        assert preview == {"action": "rename", "holders": [_HIDDEN_COUNT.model_dump()]}
        assert "carol" not in repr(preview) + str(caught.value) + repr(caught.value.extra)

        await _as("carol", lambda: preset_ops.delete_preset("carol-secret"))
        await _as("bob", lambda: preset_ops.rename_preset("q", "q2"))
        assert await _listed("bob") == ["q2"]

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_holder_outside_the_caller_s_reach_refuses_the_delete_as_a_count_that_names_nothing() -> None:
    async def body() -> None:
        await _bob_shares_q_and_carol_composes_it_privately()
        await _as("bob", lambda: preset_ops.unshare_preset("q"))

        with pytest.raises(ConflictError) as caught:
            await _as("bob", lambda: preset_ops.delete_preset("q"))
        assert caught.value.message == (
            "preset 'q' cannot be deleted — held by:\n"
            "- preset: 1 you may not read\n"
            "ask their owners to remove those references first"
        )
        assert caught.value.extra == {"holders": [_HIDDEN_COUNT.model_dump()]}
        preview = await _as("bob", lambda: preset_ops.preset_referees("q", "delete"))
        assert preview == {"action": "delete", "holders": [_HIDDEN_COUNT.model_dump()]}
        assert "carol" not in repr(preview) + str(caught.value) + repr(caught.value.extra)

        await _as("carol", lambda: preset_ops.delete_preset("carol-secret"))
        await _as("bob", lambda: preset_ops.delete_preset("q"))
        assert await _listed("bob") == []

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_body_the_walk_cannot_read_fails_its_owner_s_list_alone() -> None:
    async def body() -> None:
        await _as("alice", lambda: _create("p"))
        await store_preset_body(
            "broken",
            "plan_tool",
            {"plan": "x"},
            ownership=PresetOwnership(owner="carol").model_dump(mode="json"),
        )

        assert await _listed("alice") == ["p"]
        with pytest.raises(OperationFailedError) as caught:
            await _as("carol", preset_ops.list_presets)
        assert caught.value.message == "stored preset 'broken': plan must be an object; got str"

    run_within(instance.app.app_context(_manifest()), body)


@pytest.mark.usefixtures("versioning_pg", "gate_on")
def test_a_body_the_walk_cannot_read_outside_the_caller_s_reach_fails_the_caller_s_gather_naming_nothing() -> None:
    async def body() -> None:
        await _as("bob", lambda: _create("q"))
        await store_preset_body(
            "secret", "plan_tool", {"plan": "x"}, ownership=PresetOwnership(owner="carol").model_dump(mode="json")
        )

        for act in (
            lambda: preset_ops.delete_preset("q"),
            lambda: preset_ops.preset_referees("q", "delete"),
            lambda: preset_ops.rename_preset("q", "q2"),
            lambda: preset_ops.preset_referees("q", "rename"),
        ):
            with pytest.raises(OperationFailedError) as caught:
                await _as("bob", act)
            assert caught.value.message == (
                "a stored preset you may not read cannot be read by the reference walk; ask its owner to delete it"
            )
            assert caught.value.extra == {}
        assert await _listed("bob") == ["q"]

        await _as("carol", lambda: preset_ops.delete_preset("secret"))
        await _as("bob", lambda: preset_ops.delete_preset("q"))
        assert await _listed("bob") == []

    run_within(instance.app.app_context(_manifest()), body)
