"""The ownership acts' three notification texts, each read off its act's row, and the ids they are written under."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.ownership import tells
from tai42_skeleton.ownership.end_rows import EndRow, KindNames, RevokedConnection, ThingHolders, WorksOn
from tai42_skeleton.ownership.transfer_rows import TransferRow

AT = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


def _transfer(**fields: Any) -> TransferRow:
    base = TransferRow(
        id="5d1c3b8e-0000-4000-8000-000000000001",
        kind="presets",
        name="weekly",
        former_owner="p-alice",
        former_owner_name="Alice",
        former_owner_kind="human",
        owner="p-admin",
        owner_name="Ada",
        transferred_by="p-admin",
        transferred_by_name="Ada",
        transferred_at=AT,
        landed_at=AT,
    )
    return dataclasses.replace(base, **fields)


def _end(**fields: Any) -> EndRow:
    base = EndRow(
        id="5d1c3b8e-0000-4000-8000-000000000002",
        principal="p-bob",
        principal_name="Bob",
        principal_kind="human",
        performed_by="p-admin",
        performed_by_name="Ada",
        administrator="p-admin",
        administrator_name="Ada",
        administrator_kind="human",
        kind="disabled",
        works_on=WorksOn(),
        holders=[],
        expired=[],
        revoked=[],
        removed_with_account=[],
        passed=[],
        needs_key=[],
        released=[],
        written_at=AT,
        done_at=AT,
        administrator_told_at=None,
        owner_told_at=None,
    )
    return dataclasses.replace(base, **fields)


def _holder(summary: str) -> ReferenceHolder:
    return ReferenceHolder(kind="hook", tag="hooks", name="a-hook", summary=summary)


def test_a_person_reads_the_transfer_of_their_thing() -> None:
    assert tells.transfer_text(_transfer(), "preset") == (
        "Ada transferred your preset weekly to Ada at 2026-12-04T10:00:00+00:00."
    )


def test_a_service_principal_s_transfer_names_the_principal() -> None:
    row = _transfer(former_owner_name="nightly-bot", former_owner_kind="service")
    assert tells.transfer_text(row, "preset") == (
        "Ada transferred nightly-bot's preset weekly to Ada at 2026-12-04T10:00:00+00:00."
    )


def test_the_transfer_text_of_the_deployment_s_thing_reads_your_thing() -> None:
    row = _transfer(former_owner="deployment", former_owner_name="deployment", former_owner_kind="deployment")
    assert tells.transfer_text(row, "preset") == (
        "Ada transferred your preset weekly to Ada at 2026-12-04T10:00:00+00:00."
    )


def test_the_administrator_reads_every_clause_with_something_in_it() -> None:
    row = _end(
        kind="removed",
        expired=["s-1", "s-2"],
        revoked=[
            RevokedConnection(name="c-1", vendor_revocation="revoked"),
            RevokedConnection(name="c-2", vendor_revocation="failed"),
            RevokedConnection(name="c-3", vendor_revocation=None),
        ],
        removed_with_account=[
            KindNames(kind="connections", noun="connections", names=["c-1", "c-2", "c-3"]),
            KindNames(kind="gizmos", noun="gizmos", names=["g-1"]),
        ],
        holders=[
            ThingHolders(kind="gizmos", noun="gizmo", name="g-1", holders=[_holder("hook 'on-push' names 'g-1'")]),
            ThingHolders(kind="gizmos", noun="gizmo", name="g-kept", holders=[_holder("hook 'other' names 'g-kept'")]),
        ],
        passed=[
            KindNames(kind="presets", noun="presets", names=["weekly", "daily"]),
            KindNames(kind="hooks", noun="hooks", names=["on-push"]),
        ],
        needs_key=["on-push"],
    )
    assert tells.administrator_text(row) == (
        "Bob's account was removed. Expired: 2 sessions. Revoked: 3 connections (c-1, c-2, c-3). "
        "Not revoked at the vendor, revoke there: c-2. "
        "Removed with the account: 3 connections (c-1, c-2, c-3), 1 gizmos (g-1). "
        "Used by others, whose uses fail from now on: gizmo g-1 (hook 'on-push' names 'g-1'). "
        "Passed to you: 2 presets, 1 hooks (weekly, daily, on-push). "
        "Need a key of yours to run as: on-push (a route targeting a session, a session of yours too; one naming a "
        "connection, a connection of yours or the deployment's shared one too)."
    )


def test_a_clause_with_nothing_in_it_is_left_out() -> None:
    row = _end(passed=[KindNames(kind="presets", noun="presets", names=[])])
    assert tells.administrator_text(row) == "Bob's account was disabled."


def test_the_re_enabled_person_reads_who_disabled_them_and_what_passed_to_whom() -> None:
    row = _end(
        passed=[
            KindNames(kind="presets", noun="presets", names=["weekly"]),
            KindNames(kind="hooks", noun="hooks", names=["a", "b"]),
        ]
    )
    assert tells.owner_text(row) == (
        "Ada disabled your account at 2026-12-04T10:00:00+00:00. Passed to Ada: 1 presets (weekly), 2 hooks (a, b)."
    )


def test_a_re_enabled_person_whose_end_passed_nothing_reads_so() -> None:
    assert (
        tells.owner_text(_end())
        == "Ada disabled your account at 2026-12-04T10:00:00+00:00. Nothing of yours passed to Ada."
    )


def test_a_re_enabled_service_principal_s_tell_names_the_principal() -> None:
    row = _end(principal_name="nightly-bot", principal_kind="service")
    assert tells.owner_text(row) == (
        "Ada disabled nightly-bot's account at 2026-12-04T10:00:00+00:00. Nothing of nightly-bot's passed to Ada."
    )


def test_the_tell_text_of_the_re_enabled_deployment_s_own_principal_reads_your_account() -> None:
    row = _end(principal="deployment", principal_name="deployment", principal_kind="deployment")
    assert tells.owner_text(row) == (
        "Ada disabled your account at 2026-12-04T10:00:00+00:00. Nothing of yours passed to Ada."
    )


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def record(message: str, **fields: Any) -> dict[str, Any]:
        calls.append({"message": message, **fields})
        return {}

    monkeypatch.setattr(tells, "record_notification", record)
    return calls


async def test_each_tell_is_the_platform_s_write_to_its_one_reader_under_its_row_s_id(
    written: list[dict[str, Any]],
) -> None:
    transfer = _transfer(former_owner_kind="service")
    end = _end()
    await tells.tell_former_owner(transfer, "preset")
    await tells.tell_administrator(end, "p-other", "human")
    await tells.tell_ended_principal(end)

    addressed = [(call["address"].principal, call["address"].kind) for call in written]
    assert addressed == [("p-alice", "service"), ("p-other", "human"), ("p-bob", "human")]
    ids = [call["notification_id"] for call in written]
    assert ids == [
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"owner_transfers\n{transfer.id}\np-alice")),
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"principal_ends\n{end.id}\np-other")),
        str(uuid.uuid5(uuid.NAMESPACE_URL, f"principal_ends\n{end.id}\np-bob")),
    ]
    assert all(set(call) == {"message", "address", "notification_id"} for call in written)
