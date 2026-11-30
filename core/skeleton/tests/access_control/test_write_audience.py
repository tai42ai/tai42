"""The one write clamp: the writer's role off the bound identity decides what a write addresses.

The person join is a fake answering one member of two principals, ``alice`` and ``alice-2``, and
``None`` for every other principal.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.accounts import MemberEntry
from tai42_contract.errors import UnavailableError

from tai42_skeleton.access_control import management
from tai42_skeleton.access_control import settings as settings_module
from tai42_skeleton.access_control import write_audience as write_audience_module
from tai42_skeleton.access_control.write_audience import (
    Addressee,
    AudienceOutsidePersonError,
    UnknownAudienceError,
    clamp_write_audience,
)
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY, INTERNAL_PRINCIPAL, CallerIdentity

from .._fakes.principal_rows import principal_rows

PRINCIPALS: dict[str, PrincipalKind] = {
    "alice": "human",
    "alice-2": "human",
    "bob": "human",
    "robot": "service",
    "root": "human",
}
ALICE_MEMBER = MemberEntry(
    id="m-alice", email="alice@x.test", created_at=datetime.now(UTC), principal_ids=["alice", "alice-2"]
)


@pytest.fixture
def principal_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Access control on over the rows of ``PRINCIPALS``; the principal rows read."""
    return principal_rows(monkeypatch, PRINCIPALS)


@pytest.fixture(autouse=True)
def join_asks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The person join answering ``ALICE_MEMBER`` for either of its principals and ``None`` otherwise; the asks."""
    asks: list[str] = []

    async def _member_claiming(principal_id: str) -> MemberEntry | None:
        asks.append(principal_id)
        return ALICE_MEMBER if principal_id in ALICE_MEMBER.principal_ids else None

    monkeypatch.setattr(write_audience_module, "member_claiming", _member_claiming)
    return asks


@contextmanager
def _bound(identity: CallerIdentity) -> Iterator[None]:
    token = set_execution_identity(identity)
    try:
        yield
    finally:
        reset_execution_identity(token)


ALICE_ACCOUNT = CallerIdentity(user_id="alice", principal="alice")
ALICE_KEY = CallerIdentity(user_id="k-alice", principal="alice")
ROBOT_KEY = CallerIdentity(user_id="k-robot", principal="robot")
ROOT_ACCOUNT = CallerIdentity(user_id="root", principal="root", is_admin=True)
ROOT_KEY = CallerIdentity(user_id="k-root", principal="root", is_admin=True)


@pytest.mark.parametrize("writer", [ALICE_ACCOUNT, ALICE_KEY], ids=["account", "key"])
async def test_a_member_s_write_with_no_audience_addresses_their_principal_and_asks_no_join(
    principal_reads: list[str], join_asks: list[str], writer: CallerIdentity
) -> None:
    with _bound(writer):
        assert await clamp_write_audience(None) == Addressee(principal="alice", kind="human")
    assert join_asks == []


@pytest.mark.parametrize("writer", [ROOT_ACCOUNT, ROOT_KEY], ids=["account", "key"])
async def test_an_administrator_s_write_with_no_audience_is_deployment_wide_and_reads_no_row(
    principal_reads: list[str], writer: CallerIdentity
) -> None:
    with _bound(writer):
        assert await clamp_write_audience(None) is None
    assert principal_reads == []


async def test_a_service_principal_s_key_addresses_its_service_principal(principal_reads: list[str]) -> None:
    with _bound(ROBOT_KEY):
        assert await clamp_write_audience(None) == Addressee(principal="robot", kind="service")


@pytest.mark.parametrize("writer", [ALICE_ACCOUNT, ALICE_KEY], ids=["account", "key"])
async def test_a_member_naming_their_own_principal_lands_as_given_and_asks_no_join(
    principal_reads: list[str], join_asks: list[str], writer: CallerIdentity
) -> None:
    with _bound(writer):
        assert await clamp_write_audience("alice") == Addressee(principal="alice", kind="human")
    assert join_asks == []


@pytest.mark.parametrize("writer", [ALICE_ACCOUNT, ALICE_KEY], ids=["account", "key"])
async def test_a_member_naming_their_person_s_other_principal_lands_through_one_join(
    principal_reads: list[str], join_asks: list[str], writer: CallerIdentity
) -> None:
    with _bound(writer):
        assert await clamp_write_audience("alice-2") == Addressee(principal="alice-2", kind="human")
    assert join_asks == ["alice"]


async def test_a_principal_no_accounts_provider_owns_may_address_only_itself(
    principal_reads: list[str], join_asks: list[str]
) -> None:
    with _bound(CallerIdentity(user_id="k-bob", principal="bob")), pytest.raises(AudienceOutsidePersonError):
        await clamp_write_audience("alice")
    assert join_asks == ["bob"]


async def test_the_join_s_refusal_reaches_the_writer(
    principal_reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _two_claimants(principal_id: str) -> MemberEntry | None:
        raise UnavailableError(f"principal {principal_id} is claimed by two accounts providers: a, b")

    monkeypatch.setattr(write_audience_module, "member_claiming", _two_claimants)
    with _bound(ALICE_KEY), pytest.raises(UnavailableError, match="principal alice is claimed by two"):
        await clamp_write_audience("alice-2")


@pytest.mark.parametrize("writer", [ALICE_ACCOUNT, ALICE_KEY], ids=["account", "key"])
async def test_a_member_naming_another_person_s_principal_is_refused_with_one_text(
    principal_reads: list[str], writer: CallerIdentity
) -> None:
    with _bound(writer), pytest.raises(AudienceOutsidePersonError) as refused:
        await clamp_write_audience("bob")
    assert str(refused.value) == "a write may address only a principal of the writer's own person"


@pytest.mark.parametrize("writer", [ROOT_ACCOUNT, ROOT_KEY], ids=["account", "key"])
async def test_an_administrator_names_any_principal_with_its_kind_and_asks_no_join(
    principal_reads: list[str], join_asks: list[str], writer: CallerIdentity
) -> None:
    with _bound(writer):
        assert await clamp_write_audience("bob") == Addressee(principal="bob", kind="human")
        assert await clamp_write_audience("robot") == Addressee(principal="robot", kind="service")
    assert principal_reads == ["bob", "robot"]
    assert join_asks == []


@pytest.mark.parametrize("writer", [ROOT_ACCOUNT, ALICE_KEY], ids=["administrator-account", "member-key"])
async def test_an_audience_no_principal_bears_is_refused_whatever_the_role(
    principal_reads: list[str], writer: CallerIdentity
) -> None:
    with _bound(writer), pytest.raises(UnknownAudienceError) as refused:
        await clamp_write_audience("ghost")
    assert str(refused.value) == "audience ghost names no principal"
    assert isinstance(refused.value, ValueError)


async def test_a_platform_write_binds_no_principal_and_addresses_as_given(principal_reads: list[str]) -> None:
    assert await clamp_write_audience(None) is None
    with _bound(INTERNAL_PRINCIPAL):
        assert await clamp_write_audience("bob") == Addressee(principal="bob", kind="human")


async def test_with_access_control_off_the_deployment_principal_is_the_one_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_store(user_id: str) -> None:
        raise AssertionError("no principal store is read with access control off")

    monkeypatch.setattr(management, "get_principal", _no_store)
    monkeypatch.setattr(settings_module, "access_control_settings", lambda: SimpleNamespace(enable=False))
    with _bound(DEPLOYMENT_IDENTITY):
        assert await clamp_write_audience(None) is None
        assert await clamp_write_audience("deployment") == Addressee(principal="deployment", kind="human")
        with pytest.raises(UnknownAudienceError, match="audience alice names no principal"):
            await clamp_write_audience("alice")
