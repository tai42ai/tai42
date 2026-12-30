"""The one ownership check — its ``read, use`` row and its owner row, under either gate — and the list's reach."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any, ClassVar

import pytest
from tai42_contract.ownership import (
    KeySharesWithEveryoneError,
    KindNoun,
    MemberSharesWithEveryoneError,
    OwnedKind,
    OwnedRecord,
    OwnershipAct,
    OwnershipLevel,
    RecordDisabledError,
    RecordOutOfReachError,
    UnknownShareeError,
)

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, INTERNAL_PRINCIPAL
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.operations.limits import person as person_module
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.ownership.check import (
    act_refusals,
    check_act,
    check_acts,
    check_principal_act,
    check_principal_acts,
    check_share_with,
    records_in_reach,
    records_permitting,
)

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.person_limits import MemoryPersonLimits

FEATURE = "widgets-feature"
OUT_OF_REACH = r"^widget w1 is not yours or does not exist$"
DISABLED = r"^widget w1 is disabled$"
KIND = OwnedKind(level=OwnershipLevel.TEAM, key="widgets", feature=FEATURE, noun=KindNoun(one="widget", many="widgets"))
OWNER_ACTS = [
    OwnershipAct.EDIT,
    OwnershipAct.NEW_VERSION,
    OwnershipAct.SHARE,
    OwnershipAct.UNSHARE,
    OwnershipAct.DELETE,
]


class Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = KIND


class WidgetOfAnotherFeature(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = KIND.model_copy(update={"feature": "another-feature"})


def _widget(*, shared_with: list[str] | str | None = None, enabled: bool = True) -> Widget:
    if shared_with is None:
        return Widget(owner="alice", enabled=enabled)
    return Widget(owner="alice", visibility="shared", shared_with=shared_with, enabled=enabled)  # pyright: ignore[reportArgumentType]


_OF_ANOTHER_FEATURE = WidgetOfAnotherFeature(owner="alice", visibility="shared", shared_with="*")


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
        await check_act(_widget(), act, name="w1")


async def test_a_minted_key_acts_as_its_principal(role_reads: list[Collection[str]]):
    with bound_caller_identity("key-1", owner="alice"):
        await check_act(_widget(), OwnershipAct.EDIT, name="w1")


@pytest.mark.parametrize("shared_with", [["bob"], "*"])
@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE])
async def test_a_sharee_reads_and_uses_an_enabled_record(
    role_reads: list[Collection[str]], shared_with: list[str] | str, act: OwnershipAct
):
    with bound_caller_identity("bob"):
        await check_act(_widget(shared_with=shared_with), act, name="w1")

    assert role_reads == [{FEATURE}]


@pytest.mark.parametrize("act", OWNER_ACTS)
async def test_a_sharee_does_no_owner_act(role_reads: list[Collection[str]], act: OwnershipAct):
    with (
        bound_caller_identity("bob"),
        pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH),
    ):
        await check_act(_widget(shared_with="*"), act, name="w1")


@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE])
async def test_a_principal_not_named_does_not_reach_a_record(role_reads: list[Collection[str]], act: OwnershipAct):
    with (
        bound_caller_identity("carol"),
        pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH),
    ):
        await check_act(_widget(shared_with=["bob"]), act, name="w1")


async def test_a_private_record_is_reached_by_its_owner_alone(role_reads: list[Collection[str]]):
    with bound_caller_identity("bob", is_admin=True), pytest.raises(RecordOutOfReachError):
        await check_act(_widget(), OwnershipAct.READ, name="w1")


async def test_a_sharee_whose_role_does_not_read_the_feature_does_not_reach_it(role_reads: list[Collection[str]]):
    with (
        bound_caller_identity("bob"),
        pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH),
    ):
        await check_act(_OF_ANOTHER_FEATURE, OwnershipAct.USE, name="w1")


async def test_nobody_bound_reaches_nothing_with_access_control_on(role_reads: list[Collection[str]]):
    with bound_caller_identity(None), pytest.raises(RecordOutOfReachError):
        await check_act(_widget(shared_with="*"), OwnershipAct.READ, name="w1")


async def test_a_disabled_record_is_read_by_its_owner_and_used_by_nobody(role_reads: list[Collection[str]]):
    disabled = _widget(shared_with="*", enabled=False)

    with bound_caller_identity("alice"):
        await check_act(disabled, OwnershipAct.READ, name="w1")
        await check_act(disabled, OwnershipAct.EDIT, name="w1")
        with pytest.raises(RecordDisabledError, match=DISABLED):
            await check_act(disabled, OwnershipAct.USE, name="w1")


@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE])
async def test_a_sharee_neither_reads_nor_uses_a_disabled_record(role_reads: list[Collection[str]], act: OwnershipAct):
    with bound_caller_identity("bob"), pytest.raises(RecordDisabledError, match=DISABLED):
        await check_act(_widget(shared_with=["bob"], enabled=False), act, name="w1")


@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE, *OWNER_ACTS])
async def test_the_deployment_does_every_act_with_access_control_off(gate_off: None, act: OwnershipAct):
    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        await check_act(_widget(), act, name="w1")


async def test_a_disabled_record_is_used_by_nobody_with_access_control_off(gate_off: None):
    with (
        execution_identity_scope(DEPLOYMENT_IDENTITY),
        pytest.raises(RecordDisabledError, match=DISABLED),
    ):
        await check_act(_widget(enabled=False), OwnershipAct.USE, name="w1")


@pytest.mark.parametrize("gate", [True, False])
@pytest.mark.parametrize("act", [OwnershipAct.READ, OwnershipAct.USE, *OWNER_ACTS])
async def test_the_internal_principal_is_admitted_under_either_gate(
    monkeypatch: pytest.MonkeyPatch, gate: bool, act: OwnershipAct
):
    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=gate))

    with execution_identity_scope(INTERNAL_PRINCIPAL):
        await check_act(_widget(), act, name="w1")


async def test_a_list_holds_the_callers_reach(role_reads: list[Collection[str]]):
    own_disabled = Widget(owner="bob", enabled=False)
    named = _widget(shared_with=["bob"])
    everyone = _widget(shared_with="*")
    shared_disabled = _widget(shared_with=["bob"], enabled=False)
    private = _widget()
    others = _widget(shared_with=["carol"])

    with bound_caller_identity("bob"):
        reached = await records_in_reach(enumerate([own_disabled, named, everyone, shared_disabled, private, others]))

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
            enumerate([own, own_disabled, named, shared_disabled, private]), OwnershipAct.USE
        )

    assert usable == [(0, own), (2, named)]
    assert role_reads == [{FEATURE}]


async def test_the_refusals_of_an_act_are_those_the_check_raises_for_each_record(role_reads: list[Collection[str]]):
    keyed = {
        "own": Widget(owner="bob"),
        "own_disabled": Widget(owner="bob", enabled=False),
        "named": _widget(shared_with=["bob"]),
        "shared_disabled": _widget(shared_with=["bob"], enabled=False),
        "private": _widget(),
    }

    with bound_caller_identity("bob"):
        uses = await act_refusals(keyed.items(), OwnershipAct.USE)
        assert role_reads == [{FEATURE}]
        deletes = await act_refusals(keyed.items(), OwnershipAct.DELETE)

    assert role_reads == [{FEATURE}]
    not_theirs = {
        name: f"widget {name} is not yours or does not exist" for name in ("named", "shared_disabled", "private")
    }
    assert {name: str(refusal) for name, refusal in deletes.items() if refusal is not None} == not_theirs
    assert {name: str(refusal) for name, refusal in uses.items() if refusal is not None} == {
        "own_disabled": "widget own_disabled is disabled",
        "shared_disabled": "widget shared_disabled is disabled",
        "private": not_theirs["private"],
    }


async def test_records_each_used_by_their_sharee_are_checked_on_one_role_read(role_reads: list[Collection[str]]):
    keyed = [("w1", Widget(owner="bob")), ("w2", _widget(shared_with=["bob"])), ("w3", _widget(shared_with="*"))]

    with bound_caller_identity("bob"):
        await check_acts(keyed, OwnershipAct.USE)

    assert role_reads == [{FEATURE}]


async def test_the_first_record_refused_raises_its_refusal_and_ends_the_check(role_reads: list[Collection[str]]):
    keyed = [("w0", Widget(owner="bob")), ("w1", _widget()), ("w2", _widget(shared_with=["bob"]))]

    with bound_caller_identity("bob"), pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH):
        await check_acts(keyed, OwnershipAct.USE)

    assert role_reads == []


async def test_a_disabled_record_among_others_is_refused_as_disabled(role_reads: list[Collection[str]]):
    keyed = [("w0", Widget(owner="bob")), ("w1", _widget(shared_with=["bob"], enabled=False))]

    with bound_caller_identity("bob"), pytest.raises(RecordDisabledError, match=DISABLED):
        await check_acts(keyed, OwnershipAct.USE)


async def test_a_list_leaves_out_what_the_role_does_not_read(role_reads: list[Collection[str]]):
    own = Widget(owner="bob")

    with bound_caller_identity("bob"):
        reached = await records_in_reach([("own", own), ("everyone", _OF_ANOTHER_FEATURE)])

    assert reached == [("own", own)]


async def test_a_list_of_own_records_asks_no_role(role_reads: list[Collection[str]]):
    with bound_caller_identity("alice"):
        reached = await records_in_reach(enumerate([_widget(), _widget(enabled=False)]))

    assert len(reached) == 2
    assert role_reads == []


async def test_a_list_holds_every_record_for_the_deployment_with_access_control_off(gate_off: None):
    keyed = [("w1", _widget()), ("w2", _widget(shared_with=["bob"], enabled=False))]

    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        assert await records_in_reach(keyed) == keyed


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
        await check_principal_act("alice", _widget(), OwnershipAct.USE, name="w1")

    assert principal_role_reads == []


async def test_a_record_the_acting_principal_owns_is_out_of_a_named_principal_s_reach(
    principal_role_reads: list[tuple[str, Collection[str]]],
):
    with bound_caller_identity("alice"), pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH):
        await check_principal_act("bob", _widget(), OwnershipAct.USE, name="w1")


async def test_a_named_sharee_uses_a_record_while_its_own_role_reads_the_feature(
    principal_role_reads: list[tuple[str, Collection[str]]],
):
    with bound_caller_identity("root", is_admin=True):
        await check_principal_act("bob", _widget(shared_with=["bob"]), OwnershipAct.USE, name="w1")
        with pytest.raises(RecordOutOfReachError, match=OUT_OF_REACH):
            await check_principal_act("bob", _OF_ANOTHER_FEATURE, OwnershipAct.USE, name="w1")

    assert principal_role_reads == [("bob", {FEATURE}), ("bob", {"another-feature"})]


async def test_a_named_owner_does_not_use_its_disabled_record(principal_role_reads: list[tuple[str, Collection[str]]]):
    with bound_caller_identity("root", is_admin=True), pytest.raises(RecordDisabledError, match=DISABLED):
        await check_principal_act("alice", _widget(enabled=False), OwnershipAct.USE, name="w1")


async def test_a_named_principal_owns_every_record_with_access_control_off(gate_off: None):
    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        await check_principal_act("deployment", _widget(), OwnershipAct.USE, name="w1")


async def test_a_named_principal_s_acts_read_its_role_once_and_name_the_first_record_refused(
    principal_role_reads: list[tuple[str, Collection[str]]],
):
    shared = [("w1", _widget(shared_with=["bob"])), ("w2", _widget(shared_with="*"))]
    with bound_caller_identity("root", is_admin=True):
        await check_principal_acts("bob", shared, OwnershipAct.USE)
        with pytest.raises(RecordOutOfReachError, match=r"^widget w3 is not yours or does not exist$"):
            await check_principal_acts("bob", [*shared, ("w3", _widget())], OwnershipAct.USE)

    assert principal_role_reads == [("bob", {FEATURE}), ("bob", {FEATURE})]


# -- whom a record may be shared with -------------------------------------------------------------


class _PrincipalRows:
    """Alice and bob, two people; ``named`` lists every set of ids whose rows were read."""

    def __init__(self) -> None:
        self.named: list[Sequence[str]] = []

    async def get_principal(self, user_id: str) -> dict[str, Any] | None:
        names = {"alice": "Alice Acme", "bob": "Bob Acme"}
        if user_id not in names:
            return None
        return {"user_id": user_id, "kind": "human", "display_name": names[user_id]}

    async def principal_policies(self, user_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        self.named.append(user_ids)
        return {user_id: {} for user_id in user_ids if user_id in ("alice", "bob")}


@pytest.fixture
def principal_rows(
    monkeypatch: pytest.MonkeyPatch, role_reads: list[Collection[str]], active_auth_providers: dict[str, Any]
) -> _PrincipalRows:
    """Gate on; no accounts provider, so each human is a person of one."""
    rows = _PrincipalRows()
    monkeypatch.setattr(check_module, "access_control_store", lambda: rows)
    monkeypatch.setattr(person_module, "access_control_store", lambda: rows)
    return rows


@pytest.mark.parametrize("is_admin", [False, True])
async def test_a_key_shares_with_nobody_but_named_principals(principal_rows: _PrincipalRows, is_admin: bool):
    with bound_caller_identity("k-1", owner="alice", is_admin=is_admin):
        with pytest.raises(
            KeySharesWithEveryoneError, match=r"^sharing with everyone is done signed in, not with a key$"
        ):
            await check_share_with("*")
        await check_share_with(["bob"])


async def test_a_member_shares_with_everyone_until_an_administrator_turns_it_off(
    principal_rows: _PrincipalRows, person_limits: MemoryPersonLimits
):
    with bound_caller_identity("alice"):
        await check_share_with("*")
        person_limits.rows["alice"] = PersonLimitsOverride(share_with_everyone=False)
        with pytest.raises(MemberSharesWithEveryoneError, match=r"^Alice Acme may not share with everyone$"):
            await check_share_with("*")
        await check_share_with(["bob"])
    with bound_caller_identity("bob"):
        await check_share_with("*")


async def test_a_share_names_principals_that_exist_read_in_one_query(principal_rows: _PrincipalRows):
    with bound_caller_identity("alice"):
        await check_share_with(["alice", "bob"])
        with pytest.raises(UnknownShareeError, match=r"^principal bbo does not exist$"):
            await check_share_with(["bob", "bbo"])
        await check_share_with(None)

    assert principal_rows.named == [["alice", "bob"], ["bob", "bbo"]]


async def test_sharing_with_everyone_needs_an_acting_principal(principal_rows: _PrincipalRows):
    with pytest.raises(OperationFailedError, match="no principal acts"):
        await check_share_with("*")


@pytest.mark.parametrize("share_with", ["*", ["ghost"]])
async def test_a_principal_that_owns_every_record_is_asked_nothing_of_a_sharing(
    principal_rows: _PrincipalRows, monkeypatch: pytest.MonkeyPatch, share_with: Any
):
    with execution_identity_scope(INTERNAL_PRINCIPAL):
        await check_share_with(share_with)
    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        await check_share_with(share_with)

    assert principal_rows.named == []
