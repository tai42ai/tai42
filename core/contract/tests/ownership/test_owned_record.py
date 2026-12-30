"""``OwnedRecord`` — its fields' defaults and every rule the contract enforces, with its text."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import ClassVar, Literal

import pytest
from pydantic import ValidationError

from tai42_contract.ownership import (
    KindNoun,
    OwnedKind,
    OwnedRecord,
    OwnershipAct,
    OwnershipLevel,
    created_ownership,
    sharing_act,
)

TEAM_KIND = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)
PERSONAL_KIND = OwnedKind(
    level=OwnershipLevel.PERSONAL, key="lockers", feature="lockers", noun=KindNoun(one="locker", many="lockers")
)
CONNECTION_KIND = OwnedKind(
    level=OwnershipLevel.PERSONAL,
    key="connections",
    feature="connections",
    noun=KindNoun(one="connection", many="connections"),
)


class Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = TEAM_KIND
    name: str


class Locker(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = PERSONAL_KIND


class Connection(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = CONNECTION_KIND


def _refused(text: str):
    return pytest.raises(ValidationError, match=re.escape(text))


def test_a_record_is_private_enabled_and_untransferred_at_write():
    record = Widget(owner="alice", name="w")

    assert record.visibility == "private"
    assert record.shared_with is None
    assert record.runs_as is None
    assert record.runs_as_fingerprint is None
    assert record.enabled is True
    assert record.transferred_by is None
    assert record.transferred_at is None


@pytest.mark.parametrize("owner", [None, ""])
def test_a_record_with_no_owner_is_refused_naming_its_kind(owner: str | None):
    with _refused("a record of kind widget has no owner: the acting principal is unbound"):
        Widget(owner=owner, name="w")  # pyright: ignore[reportArgumentType]


def test_a_record_missing_the_owner_field_is_refused_naming_its_kind():
    with _refused("a record of kind widget has no owner: the acting principal is unbound"):
        Widget.model_validate({"name": "w"})


def test_a_record_class_naming_no_kind_cannot_be_built():
    class Unnamed(OwnedRecord):
        pass

    with pytest.raises(TypeError, match="Unnamed names no ownership_kind"):
        Unnamed(owner="alice")


def test_a_team_record_is_shared_with_named_principals_or_with_everyone():
    named = Widget(owner="alice", name="w", visibility="shared", shared_with=["bob"])
    everyone = Widget(owner="alice", name="w", visibility="shared", shared_with="*")

    assert named.is_shared_with("bob")
    assert not named.is_shared_with("carol")
    assert everyone.is_shared_with("carol")
    assert not Widget(owner="alice", name="w").is_shared_with("bob")


def test_shared_with_without_visibility_shared_is_refused():
    with _refused("shared_with is present exactly where visibility is shared"):
        Widget(owner="alice", name="w", shared_with=["bob"])


def test_visibility_shared_without_shared_with_is_refused():
    with _refused("shared_with is present exactly where visibility is shared"):
        Widget(owner="alice", name="w", visibility="shared")


def test_shared_with_naming_no_principal_is_refused():
    with pytest.raises(ValidationError):
        Widget(owner="alice", name="w", visibility="shared", shared_with=[])


@pytest.mark.parametrize("shared_with", [["bob"], "*"])
def test_a_personal_record_cannot_be_shared(shared_with: list[str] | str):
    with _refused("locker is personal and cannot be shared"):
        Locker(owner="alice", visibility="shared", shared_with=shared_with)  # pyright: ignore[reportArgumentType]


def test_a_connection_is_shared_with_the_whole_deployment():
    record = Connection(owner="admin", visibility="shared", shared_with="*")

    assert record.is_shared_with("anyone")


def test_a_connection_shared_with_named_principals_is_refused():
    with _refused("a connection is shared with the whole deployment or not at all"):
        Connection(owner="admin", visibility="shared", shared_with=["bob"])


@pytest.mark.parametrize(
    ("runs_as", "runs_as_fingerprint"),
    [("key-1", None), (None, "fp-1")],
)
def test_runs_as_fingerprint_is_present_exactly_where_runs_as_is(runs_as: str | None, runs_as_fingerprint: str | None):
    with _refused("runs_as_fingerprint is present exactly where runs_as is"):
        Widget(owner="alice", name="w", runs_as=runs_as, runs_as_fingerprint=runs_as_fingerprint)


def test_a_record_runs_as_a_key_with_its_fingerprint():
    record = Widget(owner="alice", name="w", runs_as="key-1", runs_as_fingerprint="fp-1")

    assert (record.runs_as, record.runs_as_fingerprint) == ("key-1", "fp-1")


@pytest.mark.parametrize(
    ("transferred_by", "transferred_at"),
    [("admin", None), (None, datetime(2026, 1, 1, tzinfo=UTC))],
)
def test_transferred_at_is_present_exactly_where_transferred_by_is(
    transferred_by: str | None, transferred_at: datetime | None
):
    with _refused("transferred_at is present exactly where transferred_by is"):
        Widget(owner="alice", name="w", transferred_by=transferred_by, transferred_at=transferred_at)


def test_a_transferred_record_names_who_moved_it_and_when():
    at = datetime(2026, 1, 1, tzinfo=UTC)
    record = Widget(owner="bob", name="w", transferred_by="admin", transferred_at=at)

    assert (record.owner, record.transferred_by, record.transferred_at) == ("bob", "admin", at)


def test_a_rewritten_record_carries_the_fields_and_keeps_the_rest():
    record = Widget(owner="alice", name="w", runs_as="k", runs_as_fingerprint="fp")

    rewritten = record.rewritten({"owner": "bob", "enabled": False})

    assert rewritten == Widget(owner="bob", name="w", enabled=False, runs_as="k", runs_as_fingerprint="fp")
    assert record.owner == "alice"


def test_a_rewrite_its_kind_refuses_raises_its_validation_error():
    with _refused("transferred_at is present exactly where transferred_by is"):
        Widget(owner="alice", name="w").rewritten({"transferred_by": "bob"})


@pytest.mark.parametrize("share_with", [["bob"], "*"])
def test_a_reshared_record_is_shared_with_whom_it_names(share_with: list[str] | Literal["*"]):
    record = Widget(owner="alice", name="w")

    assert record.reshared(share_with) == record.model_copy(update={"visibility": "shared", "shared_with": share_with})


def test_a_record_reshared_with_none_is_private_again():
    record = Widget(owner="alice", name="w", visibility="shared", shared_with="*")

    assert record.reshared(None) == Widget(owner="alice", name="w")


def test_a_sharing_its_kind_refuses_raises_value_error_with_the_texts_joined():
    with pytest.raises(ValueError, match=r"^Value error, locker is personal and cannot be shared$"):
        Locker(owner="alice").reshared(["bob"])
    joined = "List should have at least 1 item after validation, not 0; Input should be '*'"
    with pytest.raises(ValueError, match=f"^{re.escape(joined)}$"):
        Widget(owner="alice", name="w").reshared([])


@pytest.mark.parametrize(("share_with", "act"), [(None, OwnershipAct.UNSHARE), ("*", OwnershipAct.SHARE)])
def test_the_act_of_a_re_share_is_unshare_for_none_and_share_otherwise(share_with: str | None, act: OwnershipAct):
    assert sharing_act(share_with) is act


def test_a_create_s_ownership_fields_are_the_owner_and_the_record_model_s_defaults():
    created = created_ownership("alice")

    assert created == Widget(owner="alice", name="w").model_dump(include=set(created))
    assert set(created) == {"owner", "visibility", "shared_with", "enabled"}


@pytest.mark.parametrize(
    ("shared_with", "named"),
    [(["bob"], True), (["ada", "bob"], True), (["ada"], False), ("*", False), (None, False)],
)
def test_a_record_names_a_sharee_only_where_its_list_holds_it(
    shared_with: list[str] | Literal["*"] | None, named: bool
):
    assert Widget(owner="alice", name="w").reshared(shared_with).names_sharee("bob") is named


@pytest.mark.parametrize(
    ("shared_with", "left"),
    [(["ada", "bob", "cleo"], ["ada", "cleo"]), (["bob"], None), (["ada"], ["ada"]), ("*", "*"), (None, None)],
)
def test_a_record_without_a_sharee_keeps_the_others_and_is_private_where_none_is_left(
    shared_with: list[str] | Literal["*"] | None, left: list[str] | Literal["*"] | None
):
    record = Widget(owner="alice", name="w", enabled=False).reshared(shared_with)

    assert record.without_sharee("bob") == record.reshared(left)
