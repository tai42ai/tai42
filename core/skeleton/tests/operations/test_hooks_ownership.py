"""A hook as an owned record: the owner stamped at create, the owner's writes, the share act, the reach."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.hooks import HookParams
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution
from tai42_skeleton.authz.execution import RunsAsWriteError
from tai42_skeleton.hooks.managers.base_hooks_manager import hook_fire_scope
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.operations import hooks as hooks_ops
from tai42_skeleton.operations import ownership_acts
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.ownership import standing as standing_module

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_caller_identity

_GATE_OFF = AccessControlSettings(enable=False)


def _key_of(owner: str) -> AccessPolicy:
    return AccessPolicy(scopes=["hooks"], policy_data={OWNER_USER_ID_CLAIM: owner, KEY_FINGERPRINT_CLAIM: "fp"})


_POLICIES = {"k-alice": _key_of("alice"), "k-bob": _key_of("bob")}


@pytest.fixture(autouse=True)
def _hook_tools_served(serve_tools) -> None:
    serve_tools("forward")


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> InMemoryHooksManager:
    mgr = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr(hooks_ops, "get_hooks_manager", lambda: mgr)
    return mgr


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> list[Collection[str]]:
    """Access control on; the write rule reads the canned keys; every role reads ``hooks``; no standing is read."""
    asked: list[Collection[str]] = []

    async def _readable(tags: Collection[str]) -> frozenset[str]:
        asked.append(set(tags))
        return frozenset(tags)

    async def _fingerprint(caller: object, kind: str, runs_as: str | None, *, owner: str) -> str | None:
        policy = _POLICIES.get(runs_as or "")
        if policy is None or authority.owner_of(policy.policy_data) != owner:
            raise RunsAsWriteError(execution.RUNS_AS_NOT_HELD)
        return "fp"

    set_access_control(monkeypatch, enable=True)

    @asynccontextmanager
    async def _standing_unread(_kind: object, owner: str | None) -> AsyncIterator[str | None]:
        yield owner

    monkeypatch.setattr(standing_module, "owned_write", _standing_unread)
    monkeypatch.setattr(ownership_acts, "owned_write", _standing_unread)
    monkeypatch.setattr(hooks_ops, "owned_write", _standing_unread)
    monkeypatch.setattr(hooks_ops, "resolve_caller", _caller)
    monkeypatch.setattr(check_module, "readable_feature_tags", _readable)
    monkeypatch.setattr(hooks_ops, "assert_runs_as_bindable", _fingerprint)
    return asked


async def _caller() -> authority.Caller:
    return authority.Caller(caller_id=None, policy=AccessPolicy(scopes=[]), is_admin=False, owner_claim=None)


async def _register(name: str, runs_as: str | None) -> None:
    await hooks_ops.register_hook(name=name, topic="t", tool="forward", runs_as=runs_as)


async def _listed_names() -> list[str]:
    return [item["name"] for item in (await hooks_ops.list_hooks())["items"]]


async def test_gate_off_a_hook_is_the_deployment_s_private_and_enabled(
    manager: InMemoryHooksManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_access_control(monkeypatch, enable=False)
    with bound_caller_identity("deployment"):
        await _register("h1", None)
    hook = (await manager.list_hooks())["h1"]
    assert (hook.owner, hook.visibility, hook.enabled, hook.shared_with) == ("deployment", "private", True, None)


@pytest.mark.usefixtures("gate_on")
async def test_a_key_s_create_is_owned_by_its_principal_and_its_runs_as_must_be_the_owner_s(
    manager: InMemoryHooksManager,
) -> None:
    with bound_caller_identity("k-alice", owner="alice"):
        await _register("h1", "k-alice")
        with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
            await _register("h2", "k-bob")
    assert (await manager.list_hooks())["h1"].owner == "alice"
    assert "h2" not in await manager.list_hooks()


@pytest.mark.usefixtures("gate_on")
async def test_another_principal_s_writes_are_refused_and_its_list_leaves_the_hook_out(
    manager: InMemoryHooksManager,
) -> None:
    with bound_caller_identity("k-alice", owner="alice"):
        await _register("h1", "k-alice")
    with bound_caller_identity("k-bob", owner="bob"):
        assert await _listed_names() == []
        for act in (
            _register("h1", "k-bob"),
            hooks_ops.unregister_hook("h1"),
            hooks_ops.share_hook("h1", "*"),
            hooks_ops.unshare_hook("h1"),
        ):
            with pytest.raises(RecordOutOfReachError, match=r"^hook h1 is not yours or does not exist$"):
                await act
    assert (await manager.list_hooks())["h1"].owner == "alice"


@pytest.mark.usefixtures("gate_on")
async def test_a_share_reaches_the_principals_named_or_everyone_and_an_unshare_takes_it_back(
    manager: InMemoryHooksManager,
) -> None:
    with bound_caller_identity("k-alice", owner="alice"):
        await _register("h1", "k-alice")
        shared = await hooks_ops.share_hook("h1", ["bob"])
        assert (shared.visibility, shared.shared_with) == ("shared", ["bob"])
    with bound_caller_identity("k-bob", owner="bob"):
        assert await _listed_names() == ["h1"]
    with bound_caller_identity("k-carol", owner="carol"):
        assert await _listed_names() == []
    with bound_caller_identity("k-alice", owner="alice"):
        await hooks_ops.share_hook("h1", "*")
    with bound_caller_identity("k-carol", owner="carol"):
        assert await _listed_names() == ["h1"]
    with bound_caller_identity("k-alice", owner="alice"):
        unshared = await hooks_ops.unshare_hook("h1")
        assert (unshared.visibility, unshared.shared_with) == ("private", None)
        await _register("h1", "k-alice")
    with bound_caller_identity("k-bob", owner="bob"):
        assert await _listed_names() == []
    hook = (await manager.list_hooks())["h1"]
    assert (hook.owner, hook.visibility) == ("alice", "private")


@pytest.mark.usefixtures("gate_on")
async def test_an_owner_s_edit_keeps_the_hook_s_ownership(manager: InMemoryHooksManager) -> None:
    with bound_caller_identity("k-alice", owner="alice"):
        await _register("h1", "k-alice")
        await hooks_ops.share_hook("h1", ["bob"])
        await hooks_ops.register_hook(name="h1", topic="t2", tool="forward", runs_as="k-alice")
    hook = (await manager.list_hooks())["h1"]
    assert (hook.topic, hook.owner, hook.shared_with) == ("t2", "alice", ["bob"])


@pytest.mark.usefixtures("gate_on")
async def test_a_disabled_shared_hook_leaves_a_sharee_s_list_and_stays_in_its_owner_s(
    manager: InMemoryHooksManager,
) -> None:
    with bound_caller_identity("k-alice", owner="alice"):
        await _register("h1", "k-alice")
        await hooks_ops.share_hook("h1", "*")
    await hooks_ops.hook_registration().write_enabled("h1", False)
    with bound_caller_identity("k-bob", owner="bob"):
        assert await _listed_names() == []
    with bound_caller_identity("k-alice", owner="alice"):
        assert await _listed_names() == ["h1"]


async def test_a_disabled_hook_s_fire_is_refused_with_the_one_text(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (execution, check_module):
        monkeypatch.setattr(module, "access_control_settings", lambda: _GATE_OFF)
    hook = HookParams(owner="deployment", name="h1", topic="t", tool="forward", enabled=False)
    ran = False
    with pytest.raises(RecordDisabledError, match=r"^hook h1 is disabled$"):
        async with hook_fire_scope(hook, "hook"):
            ran = True
    assert ran is False


@pytest.mark.usefixtures("gate_on")
async def test_the_registration_rewrites_the_owner_and_lists_by_owner(manager: InMemoryHooksManager) -> None:
    from datetime import UTC, datetime

    from tai42_contract.ownership import ExistenceQuery, OwnerRewrite

    with bound_caller_identity("k-alice", owner="alice"):
        await _register("h1", "k-alice")
    registration = hooks_ops.hook_registration()
    assert [row.name for row in await registration.list_by_owner("alice")] == ["h1"]
    page = await registration.list_for_existence(ExistenceQuery(caller="root", owners=None, after_name=None, limit=5))
    assert [row.name for row in page] == ["h1"]
    moved_at = datetime(2026, 1, 1, tzinfo=UTC)
    await registration.rewrite_owner(
        OwnerRewrite(name="h1", owner="bob", transferred_by="root", transferred_at=moved_at)
    )
    hook = (await manager.list_hooks())["h1"]
    assert (hook.owner, hook.transferred_by, hook.transferred_at, hook.runs_as) == ("bob", "root", moved_at, "k-alice")
    with pytest.raises(RecordOutOfReachError):
        await registration.write_enabled("gone", False)
