"""The one ownership check — its ``read, use`` row and its owner row, under either gate — and the list's reach."""

from __future__ import annotations

from collections.abc import Collection
from typing import ClassVar

import pytest
from tai42_contract.ownership import (
    KindNoun,
    OwnedKind,
    OwnedRecord,
    OwnershipAct,
    OwnershipLevel,
    RecordDisabledError,
    RecordOutOfReachError,
)

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, INTERNAL_PRINCIPAL
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.ownership.check import (
    check_act,
    check_acts,
    check_principal_act,
    records_in_reach,
    records_permitting,
)

from .._fakes.caller_identity import bound_caller_identity

FEATURE = "widgets-feature"
OUT_OF_REACH = r"^widget w1 is not yours or does not exist$"
DISABLED = r"^widget w1 is disabled$"
KIND = OwnedKind(level=OwnershipLevel.TEAM, key="widgets", noun=KindNoun(one="widget", many="widgets"))
OWNER_ACTS = [
    OwnershipAct.EDIT,
    OwnershipAct.NEW_VERSION,
    OwnershipAct.SHARE,
    OwnershipAct.UNSHARE,
    OwnershipAct.DELETE,
]


class Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = KIND


def _widget(*, shared_with: list[str] | str | None = None, enabled: bool = True) -> Widget:
    if shared_with is None:
        return Widget(owner="alice", enabled=enabled)
    return Widget(owner="alice", visibility="shared", shared_with=shared_with, enabled=enabled)  # pyright: ignore[reportArgumentType]


@pytest.fixture
def role_reads(monkeypatch: pytest.MonkeyPatch) -> list[Collection[str]]:
    """Gate on; the role reads ``FEATURE``. Returns the tag sets the role was asked."""
    asked: list[Collection[str]] = []

    async def _readable(tags: Collection[str]) -> frozenset[str]:
        asked.append(set(tags))
        return frozenset(tags) & {FEATURE}

    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    monkeypatch.setattr(check_module, "readable_feature_tags", _readable)
    return asked


@pytest.fixture
def gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=False))


@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE, *OWNER_ACTS])
async def test_the_owner_does_every_act(role_reads: list[Collection[str]], act: OwnershipAct):
    with bound_caller_identity("alice"):
        await check_act(_widget(), act, name="w1", feature=FEATURE)


async def test_a_minted_key_acts_as_its_principal(role_reads: list[Collection[str]]):
    with bound_caller_identity("key-1", owner="alice"):
        await check_act(_widget(), OwnershipAct.EDIT, name="w1", feature=FEATURE)


@pytest.mark.parametrize("shared_with", [["bob"], "*"])
@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE])
async def test_a_sharee_reads_and_uses_an_enabled_record(
    role_reads: list[Collection[str]], shared_with: list[str] | str, act: OwnershipAct
):
    with bound_caller_identity("bob"):
        await check_act(_widget(shared_with=shared_with), act, name="w1", feature=FEATURE)

    assert role_reads == [{FEATURE}]


@pytest.mark.parametrize("act", OWNER_ACTS)
async def test_a_sharee_does_no_owner_act(role_reads: list[Collection[str]], act: OwnershipAct):
    with (
        bound_caller_identity("bob"),
        pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH),
    ):
        await check_act(_widget(shared_with="*"), act, name="w1", feature=FEATURE)


@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE])
async def test_a_principal_not_named_does_not_reach_a_record(role_reads: list[Collection[str]], act: OwnershipAct):
    with (
        bound_caller_identity("carol"),
        pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH),
    ):
        await check_act(_widget(shared_with=["bob"]), act, name="w1", feature=FEATURE)


async def test_a_private_record_is_reached_by_its_owner_alone(role_reads: list[Collection[str]]):
    with bound_caller_identity("bob", is_admin=True), pytest.raises(RecordOutOfReachError):
        await check_act(_widget(), OwnershipAct.READ, name="w1", feature=FEATURE)


async def test_a_sharee_whose_role_does_not_read_the_feature_does_not_reach_it(role_reads: list[Collection[str]]):
    with (
        bound_caller_identity("bob"),
        pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH),
    ):
        await check_act(_widget(shared_with="*"), OwnershipAct.USE, name="w1", feature="another-feature")


async def test_nobody_bound_reaches_nothing_with_access_control_on(role_reads: list[Collection[str]]):
    with bound_caller_identity(None), pytest.raises(RecordOutOfReachError):
        await check_act(_widget(shared_with="*"), OwnershipAct.READ, name="w1", feature=FEATURE)


async def test_a_disabled_record_is_read_by_its_owner_and_used_by_nobody(role_reads: list[Collection[str]]):
    disabled = _widget(shared_with="*", enabled=False)

    with bound_caller_identity("alice"):
        await check_act(disabled, OwnershipAct.READ, name="w1", feature=FEATURE)
        await check_act(disabled, OwnershipAct.EDIT, name="w1", feature=FEATURE)
        with pytest.raises(RecordDisabledError, match=DISABLED):
            await check_act(disabled, OwnershipAct.USE, name="w1", feature=FEATURE)


@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE])
async def test_a_sharee_neither_reads_nor_uses_a_disabled_record(role_reads: list[Collection[str]], act: OwnershipAct):
    with bound_caller_identity("bob"), pytest.raises(RecordDisabledError, match=DISABLED):
        await check_act(_widget(shared_with=["bob"], enabled=False), act, name="w1", feature=FEATURE)


@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE, *OWNER_ACTS])
async def test_the_deployment_does_every_act_with_access_control_off(gate_off: None, act: OwnershipAct):
    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        await check_act(_widget(), act, name="w1", feature=FEATURE)


async def test_a_disabled_record_is_used_by_nobody_with_access_control_off(gate_off: None):
    with (
        execution_identity_scope(DEPLOYMENT_IDENTITY),
        pytest.raises(RecordDisabledError, match=DISABLED),
    ):
        await check_act(_widget(enabled=False), OwnershipAct.USE, name="w1", feature=FEATURE)


@pytest.mark.parametrize("gate", [True, False])
@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE, *OWNER_ACTS])
async def test_the_internal_principal_is_admitted_under_either_gate(
    monkeypatch: pytest.MonkeyPatch, gate: bool, act: OwnershipAct
):
    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=gate))

    with execution_identity_scope(INTERNAL_PRINCIPAL):
        await check_act(_widget(), act, name="w1", feature=FEATURE)


async def test_a_list_holds_the_callers_reach(role_reads: list[Collection[str]]):
    own_disabled = Widget(owner="bob", enabled=False)
    named = _widget(shared_with=["bob"])
    everyone = _widget(shared_with="*")
    shared_disabled = _widget(shared_with=["bob"], enabled=False)
    private = _widget()
    others = _widget(shared_with=["carol"])

    with bound_caller_identity("bob"):
        reached = await records_in_reach(
            enumerate([own_disabled, named, everyone, shared_disabled, private, others]), feature=FEATURE
        )

    assert reached == [(0, own_disabled), (1, named), (2, everyone)]
    assert role_reads == [{FEATURE}]


async def test_the_records_permitting_a_use_are_those_the_check_lets_be_used(role_reads: list[Collection[str]]):
    own = Widget(owner="bob")
    own_disabled = Widget(owner="bob", enabled=False)
    named = _widget(shared_with=["bob"])
    shared_disabled = _widget(shared_with=["bob"], enabled=False)
    private = _widget()

    with bound_caller_identity("bob"):
        usable = await records_permitting(
            enumerate([own, own_disabled, named, shared_disabled, private]), OwnershipAct.USE, feature=FEATURE
        )

    assert usable == [(0, own), (2, named)]
    assert role_reads == [{FEATURE}]


async def test_records_each_used_by_their_sharee_are_checked_on_one_role_read(role_reads: list[Collection[str]]):
    keyed = [("w1", Widget(owner="bob")), ("w2", _widget(shared_with=["bob"])), ("w3", _widget(shared_with="*"))]

    with bound_caller_identity("bob"):
        await check_acts(keyed, OwnershipAct.USE, feature=FEATURE)

    assert role_reads == [{FEATURE}]


async def test_the_first_record_refused_raises_its_refusal_and_ends_the_check(role_reads: list[Collection[str]]):
    keyed = [("w0", Widget(owner="bob")), ("w1", _widget()), ("w2", _widget(shared_with=["bob"]))]

    with bound_caller_identity("bob"), pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH):
        await check_acts(keyed, OwnershipAct.USE, feature=FEATURE)

    assert role_reads == []


async def test_a_disabled_record_among_others_is_refused_as_disabled(role_reads: list[Collection[str]]):
    keyed = [("w0", Widget(owner="bob")), ("w1", _widget(shared_with=["bob"], enabled=False))]

    with bound_caller_identity("bob"), pytest.raises(RecordDisabledError, match=DISABLED):
        await check_acts(keyed, OwnershipAct.USE, feature=FEATURE)


async def test_a_list_leaves_out_what_the_role_does_not_read(role_reads: list[Collection[str]]):
    own = Widget(owner="bob")

    with bound_caller_identity("bob"):
        reached = await records_in_reach(
            [("own", own), ("everyone", _widget(shared_with="*"))], feature="another-feature"
        )

    assert reached == [("own", own)]


async def test_a_list_of_own_records_asks_no_role(role_reads: list[Collection[str]]):
    with bound_caller_identity("alice"):
        reached = await records_in_reach(enumerate([_widget(), _widget(enabled=False)]), feature=FEATURE)

    assert len(reached) == 2
    assert role_reads == []


async def test_a_list_holds_every_record_for_the_deployment_with_access_control_off(gate_off: None):
    keyed = [("w1", _widget()), ("w2", _widget(shared_with=["bob"], enabled=False))]

    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        assert await records_in_reach(keyed, feature=FEATURE) == keyed


# -- the check made of a named principal ----------------------------------------------------------


@pytest.fixture
def principal_role_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Collection[str]]]:
    """Gate on; a named principal's role reads ``FEATURE``. Returns each principal's role asked, with its tags."""
    asked: list[tuple[str, Collection[str]]] = []

    async def _readable(principal: str, tags: Collection[str]) -> frozenset[str]:
        asked.append((principal, set(tags)))
        return frozenset(tags) & {FEATURE}

    async def _no_bound_role(tags: Collection[str]) -> frozenset[str]:
        raise AssertionError("the acting principal's role is not the named principal's")

    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    monkeypatch.setattr(check_module, "principal_readable_feature_tags", _readable)
    monkeypatch.setattr(check_module, "readable_feature_tags", _no_bound_role)
    return asked


async def test_a_named_owner_uses_its_record_whoever_acts(principal_role_reads: list[tuple[str, Collection[str]]]):
    with bound_caller_identity("root", is_admin=True):
        await check_principal_act("alice", _widget(), OwnershipAct.USE, name="w1", feature=FEATURE)

    assert principal_role_reads == []


async def test_a_record_the_acting_principal_owns_is_out_of_a_named_principal_s_reach(
    principal_role_reads: list[tuple[str, Collection[str]]],
):
    with bound_caller_identity("alice"), pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH):
        await check_principal_act("bob", _widget(), OwnershipAct.USE, name="w1", feature=FEATURE)


async def test_a_named_sharee_uses_a_record_while_its_own_role_reads_the_feature(
    principal_role_reads: list[tuple[str, Collection[str]]],
):
    with bound_caller_identity("root", is_admin=True):
        await check_principal_act("bob", _widget(shared_with=["bob"]), OwnershipAct.USE, name="w1", feature=FEATURE)
        with pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH):
            await check_principal_act(
                "bob", _widget(shared_with=["bob"]), OwnershipAct.USE, name="w1", feature="another-feature"
            )

    assert principal_role_reads == [("bob", {FEATURE}), ("bob", {"another-feature"})]


async def test_a_named_owner_does_not_use_its_disabled_record(principal_role_reads: list[tuple[str, Collection[str]]]):
    with bound_caller_identity("root", is_admin=True), pytest.raises(RecordDisabledError, match=DISABLED):
        await check_principal_act("alice", _widget(enabled=False), OwnershipAct.USE, name="w1", feature=FEATURE)


async def test_a_named_principal_owns_every_record_with_access_control_off(gate_off: None):
    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        await check_principal_act("deployment", _widget(), OwnershipAct.USE, name="w1", feature=FEATURE)
