"""The one rule of who reads an ask, over every caller and every address."""

from __future__ import annotations

import pytest

from tai42_skeleton.interactions.readers import (
    ADDRESSED_TO_ADMINISTRATORS,
    ADDRESSED_TO_ANOTHER_IDENTITY,
    AskReader,
    current_reader,
    refusal,
)
from tai42_skeleton.interactions.store.address import AskAddress

from .._fakes.caller_identity import bound_caller_identity

_ALICES = AskAddress(audience="alice", audience_kind="human", key=None)
_ALICES_KEY_A = AskAddress(audience="alice", audience_kind="human", key="keyA")
_UNADDRESSED = AskAddress(audience=None, audience_kind=None, key=None)
_SERVICE = AskAddress(audience="svc", audience_kind="service", key="svc-key")
_DEPLOYMENTS = AskAddress(audience="deployment", audience_kind="deployment", key=None)

_MEMBER_ALICE = AskReader(principal="alice", restricted_key=None, principal_is_admin=False)
_MEMBER_BOB = AskReader(principal="bob", restricted_key=None, principal_is_admin=False)
_ADMIN = AskReader(principal="root", restricted_key=None, principal_is_admin=True)
_KEY_A = AskReader(principal="alice", restricted_key="keyA", principal_is_admin=False)
_KEY_B = AskReader(principal="alice", restricted_key="keyB", principal_is_admin=False)
_SERVICE_KEY = AskReader(principal="svc", restricted_key="svc-key", principal_is_admin=False)
_NOBODY = AskReader(principal=None, restricted_key=None, principal_is_admin=False)
_DEPLOYMENT = AskReader(principal="deployment", restricted_key=None, principal_is_admin=False)


@pytest.mark.parametrize(
    ("reader", "address", "reads"),
    [
        (_MEMBER_ALICE, _ALICES, True),
        (_MEMBER_ALICE, _ALICES_KEY_A, True),
        (_MEMBER_BOB, _ALICES, False),
        (_ADMIN, _ALICES, False),
        (_KEY_A, _ALICES_KEY_A, True),
        (_KEY_A, _ALICES, False),
        (_KEY_B, _ALICES_KEY_A, False),
        (_ADMIN, _UNADDRESSED, True),
        (_MEMBER_ALICE, _UNADDRESSED, False),
        (_KEY_A, _UNADDRESSED, False),
        (_ADMIN, _SERVICE, True),
        (_SERVICE_KEY, _SERVICE, True),
        (_MEMBER_ALICE, _SERVICE, False),
        (_KEY_A, _SERVICE, False),
        (_NOBODY, _ALICES, False),
        (_NOBODY, _UNADDRESSED, False),
        (_DEPLOYMENT, _DEPLOYMENTS, True),
        (_ADMIN, _DEPLOYMENTS, False),
    ],
    ids=[
        "owner-account",
        "owner-account-of-a-key-s-ask",
        "another-member",
        "an-administrator-of-a-member-s-ask",
        "the-key-of-its-own-ask",
        "a-key-of-an-account-s-ask",
        "a-sibling-key",
        "an-administrator-of-an-unaddressed-ask",
        "a-member-of-an-unaddressed-ask",
        "a-key-of-an-unaddressed-ask",
        "an-administrator-of-a-service-principal-s-ask",
        "the-service-principal-s-key",
        "a-member-of-a-service-principal-s-ask",
        "another-key-of-a-service-principal-s-ask",
        "no-caller-of-an-addressed-ask",
        "no-caller-of-an-unaddressed-ask",
        "the-deployment-s-own-principal-of-its-ask",
        "an-administrator-of-the-deployment-s-own-ask",
    ],
)
def test_reader_reads_an_ask_by_its_address(reader: AskReader, address: AskAddress, reads: bool) -> None:
    assert reader.reads(address) is reads


def test_refusal_names_the_administrators_for_an_unaddressed_ask_and_another_identity_otherwise() -> None:
    assert refusal(_UNADDRESSED) == ADDRESSED_TO_ADMINISTRATORS == "interaction is addressed to the administrators"
    assert refusal(_ALICES) == ADDRESSED_TO_ANOTHER_IDENTITY == "interaction is addressed to another identity"
    assert refusal(_SERVICE) == ADDRESSED_TO_ANOTHER_IDENTITY


def test_current_reader_reads_the_bound_identity() -> None:
    with bound_caller_identity("keyA", owner="alice"):
        assert current_reader() == AskReader(principal="alice", restricted_key="keyA", principal_is_admin=False)
    with bound_caller_identity("alice"):
        assert current_reader() == AskReader(principal="alice", restricted_key=None, principal_is_admin=False)
    with bound_caller_identity("root", is_admin=True):
        assert current_reader() == AskReader(principal="root", restricted_key=None, principal_is_admin=True)
    with bound_caller_identity("k-narrow", owner="root", principal_is_admin=True):
        assert current_reader() == AskReader(principal="root", restricted_key=None, principal_is_admin=True)
    assert current_reader() == _NOBODY


def test_address_round_trips_through_its_fields_with_absent_fields_none() -> None:
    assert AskAddress.of_fields(_SERVICE.as_fields()) == _SERVICE
    assert _UNADDRESSED.as_fields() == {}
    assert AskAddress.of_fields({}) == _UNADDRESSED
