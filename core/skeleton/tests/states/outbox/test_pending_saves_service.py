"""The pending-save operator methods of the states service on real Postgres: list, get, retry, discard."""

from __future__ import annotations

import logging
import uuid
from time import monotonic

import pytest
from tai42_contract.states.errors import StatePendingSaveFailedError
from tai42_contract.states.models import StateDeclaration, WriteOrigin
from tai42_contract.states.ownership import StateOwnership

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL
from tai42_skeleton.channels.notifications_sink import NotificationSubject
from tai42_skeleton.states.outbox.drain import drain_subjects
from tai42_skeleton.states.outbox.keys import record_key, subject_key_of
from tai42_skeleton.states.outbox.metrics import outbox_metrics
from tai42_skeleton.states.outbox.models import OutboxRow
from tai42_skeleton.states.service import pending_saves as pending_mod

from ..._fakes.caller_identity import bound_caller_identity, deployment_caller
from ..._fakes.ownership_check import every_role_reads_every_feature
from ..conftest import REAL_POSTGRES_FIXTURES, ProbeKind
from .conftest import SCHEMA, OutboxBed, execute

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]


@pytest.fixture
def notified(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, NotificationSubject | None]]:
    """The notices of failed saves written, each with its subject, without an interactions store."""
    messages: list[tuple[str, NotificationSubject | None]] = []

    async def _record(message: str, *, subject: NotificationSubject | None = None) -> None:
        messages.append((message, subject))

    from tai42_skeleton.channels import notifications_sink
    from tai42_skeleton.interactions import settings as interactions_settings

    monkeypatch.setattr(notifications_sink, "record_notification", _record)
    monkeypatch.setattr(interactions_settings, "interactions_store_configured", lambda: True)
    return messages


async def test_the_list_pages_newest_first_and_counts_every_status(bed: OutboxBed) -> None:
    oldest = await bed.enqueue(bed.write(bed.subject("a"), [{"op": "set", "path": ["n"], "value": 1}]))
    middle = await bed.enqueue(bed.write(bed.subject("b"), [{"op": "set", "path": ["n"], "value": 2}]))
    newest = await bed.enqueue(bed.write(bed.subject("c"), [{"op": "set", "path": ["n"], "value": 3}]))
    await bed.fail(middle)

    rows, counts = await bed.svc.list_pending_saves(status=None, limit=2, before=None)
    mine = [row.id for row in rows if bed.state in row.states]
    assert mine == [newest, middle]
    assert counts["failed"] >= 1
    assert counts["pending"] >= 2

    rows, _counts = await bed.svc.list_pending_saves(status=None, limit=50, before=middle)
    assert oldest in [row.id for row in rows]
    assert all(row.id < middle for row in rows)

    rows, _counts = await bed.svc.list_pending_saves(status="failed", limit=50, before=None)
    assert middle in [row.id for row in rows]
    assert all(row.status == "failed" for row in rows)


async def test_the_outstanding_filter_lists_every_save_not_yet_applied_failed_ones_included(bed: OutboxBed) -> None:
    pending = await bed.enqueue(bed.write(bed.subject("a"), [{"op": "set", "path": ["n"], "value": 1}]))
    failed = await bed.enqueue(bed.write(bed.subject("b"), [{"op": "set", "path": ["n"], "value": 2}]))
    await bed.fail(failed)

    rows, _counts = await bed.svc.list_pending_saves(status="outstanding", limit=50, before=None)
    mine = [(row.id, row.status) for row in rows if bed.state in row.states]
    assert mine == [(failed, "failed"), (pending, "pending")]
    unfiltered, _counts = await bed.svc.list_pending_saves(status=None, limit=50, before=None)
    assert [row.id for row in rows] == [row.id for row in unfiltered]


async def test_get_answers_the_save_or_none(bed: OutboxBed) -> None:
    row_id = await bed.enqueue(bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}]))
    row = await bed.svc.get_pending_save(row_id)
    assert isinstance(row, OutboxRow)
    assert row.status == "pending"
    assert row.states == [bed.state]
    await execute("DELETE FROM state_outbox WHERE id = %s", (row_id,))
    assert await bed.svc.get_pending_save(row_id) is None


async def test_a_retry_of_a_save_that_is_not_failed_requeues_nothing(bed: OutboxBed) -> None:
    row_id = await bed.enqueue(bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}]))
    outcome = await bed.svc.retry_pending_save(row_id)
    assert outcome.requeued is False
    assert outcome.row is None
    assert await bed.status(row_id) == "pending"


async def test_a_retried_saves_apply_latency_counts_from_its_retry(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A save failed for good two days ago; the operator's retry makes it applicable again now.
    row_id = await bed.enqueue(bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}]))
    await bed.fail(row_id)
    await execute(
        "UPDATE state_outbox SET applicable_at = clock_timestamp() - interval '2 days' WHERE id = %s", (row_id,)
    )
    latencies: list[float] = []
    monkeypatch.setattr(outbox_metrics().apply_latency_seconds, "observe", latencies.append)
    outcome = await bed.svc.retry_pending_save(row_id)
    assert outcome.requeued is True
    assert len(latencies) == 1
    assert latencies[0] < 60


async def test_a_discard_drops_a_failed_save_for_good_and_tells_the_operators(
    bed: OutboxBed, notified: list[tuple[str, NotificationSubject | None]], caplog: pytest.LogCaptureFixture
) -> None:
    row_id = await bed.enqueue(bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}]))
    await bed.fail(row_id)
    discarded = outbox_metrics().discarded
    before = discarded._value.get()
    with caplog.at_level(logging.WARNING, logger=pending_mod.__name__):
        row = await bed.svc.discard_pending_save(row_id, principal="ops-key")
    assert row is not None
    assert row.id == row_id
    assert await bed.status(row_id) is None
    assert discarded._value.get() == before + 1
    assert f"pending save {row_id} discarded by ops-key" in caplog.text
    # The save names the run it was staged in, which the runs index does not hold: no reader of its own.
    assert notified == [
        (
            f"Pending state save {row_id} was discarded: "
            "what it had not applied is dropped, records already applied stay.",
            NotificationSubject.run(bed.state, principal=None, key=None),
        )
    ]
    # The record write was never applied.
    assert await bed.svc.read(bed.state, bed.subject()) is None


async def test_a_discard_of_a_save_that_is_not_failed_drops_nothing(
    bed: OutboxBed, notified: list[tuple[str, NotificationSubject | None]]
) -> None:
    row_id = await bed.enqueue(bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}]))
    assert await bed.svc.discard_pending_save(row_id, principal=None) is None
    assert await bed.status(row_id) == "pending"
    assert notified == []


async def test_a_save_is_listed_retried_and_discarded_by_who_may_use_its_states(
    bed: OutboxBed, notified: list[tuple[str, NotificationSubject | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id = await bed.enqueue(bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}]))
    await bed.fail(row_id)
    every_role_reads_every_feature(monkeypatch)
    await bed.svc._store.write_declaration_ownership(bed.state, StateOwnership(owner="a"))

    with bound_caller_identity("b"):
        rows, counts = await bed.svc.list_pending_saves(status=None, limit=50, before=None)
        assert (rows, counts) == ([], {})
        assert await bed.svc.get_pending_save(row_id) is None
        assert await bed.svc.discard_pending_save(row_id, principal="b") is None
        assert not (await bed.svc.retry_pending_save(row_id)).requeued
    assert await bed.status(row_id) == "failed"

    with bound_caller_identity("a"):
        rows, counts = await bed.svc.list_pending_saves(status=None, limit=50, before=None)
        assert ([row.id for row in rows], counts) == ([row_id], {"failed": 1})
        assert (await bed.svc.retry_pending_save(row_id)).requeued
    assert await bed.status(row_id) is None


def _declared(name: str) -> StateDeclaration:
    return StateDeclaration(name=name, schema=SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")


async def _failed_save_over_two_states(bed: OutboxBed) -> tuple[int, str]:
    """A failed save over the bed's state and a second one; its id and the second state's name."""
    second = f"st-{uuid.uuid4().hex[:12]}"
    with deployment_caller():
        await bed.svc.put_declaration(_declared(second))
    write = bed.write(bed.subject(), [{"op": "set", "path": ["n"], "value": 1}])
    row_id = await bed.enqueue(write, write.model_copy(update={"state": second}))
    await bed.fail(row_id)
    return row_id, second


async def test_a_save_over_two_standing_states_asks_the_use_of_both(
    bed: OutboxBed, notified: list[tuple[str, NotificationSubject | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id, second = await _failed_save_over_two_states(bed)
    every_role_reads_every_feature(monkeypatch)
    await bed.svc._store.write_declaration_ownership(bed.state, StateOwnership(owner="a"))
    await bed.svc._store.write_declaration_ownership(second, StateOwnership(owner="b"))

    for owner_of_one in ("a", "b"):
        with bound_caller_identity(owner_of_one):
            assert await bed.svc.list_pending_saves(status=None, limit=50, before=None) == ([], {})
            assert await bed.svc.discard_pending_save(row_id, principal=owner_of_one) is None
    assert await bed.status(row_id) == "failed"
    await bed.svc._store.remove_declarations([second])


@pytest.mark.parametrize("act", ["delete", "removal"])
async def test_a_deleted_state_s_part_of_a_save_goes_with_it_and_the_save_is_the_standing_state_s(
    bed: OutboxBed,
    notified: list[tuple[str, NotificationSubject | None]],
    monkeypatch: pytest.MonkeyPatch,
    act: str,
) -> None:
    row_id, gone = await _failed_save_over_two_states(bed)
    whole = await bed.svc._store.outbox_row(row_id)
    assert whole is not None
    if act == "delete":
        # A save whose records are unapplied refuses the delete; one whose call failed after them does not.
        await execute(
            "UPDATE state_outbox SET failed_phase = 'calls', records_applied_at = clock_timestamp() WHERE id = %s",
            (row_id,),
        )
        with deployment_caller():
            await bed.svc.delete_declaration(gone)
        await execute(
            "UPDATE state_outbox SET failed_phase = 'records', records_applied_at = NULL WHERE id = %s", (row_id,)
        )
    else:
        await bed.svc._store.remove_declarations([gone])

    left = await bed.svc._store.outbox_row(row_id)
    assert left is not None
    assert left.states == [bed.state]
    assert left.records == [item for item in whole.records if item.write and item.write.state == bed.state]
    assert left.subjects == [staged for staged in whole.subjects if staged.state == bed.state]
    assert left.record_keys == [record_key(bed.state, bed.subject())]
    assert (left.subject_keys, left.targets, left.calls) == (whole.subject_keys, whole.targets, whole.calls)

    with deployment_caller():
        await bed.svc.put_declaration(_declared(gone))
        await bed.svc.delete_declaration(gone)
        await bed.svc.put_declaration(_declared(gone))
    every_role_reads_every_feature(monkeypatch)
    await bed.svc._store.write_declaration_ownership(bed.state, StateOwnership(owner="a"))
    await bed.svc._store.write_declaration_ownership(gone, StateOwnership(owner="b"))
    with bound_caller_identity("b"):
        assert await bed.svc.list_pending_saves(status=None, limit=50, before=None) == ([], {})
        assert not (await bed.svc.retry_pending_save(row_id)).requeued
        assert await bed.svc.discard_pending_save(row_id, principal="b") is None
        assert await bed.svc.read(gone, bed.subject()) is None
        await bed.svc.replace(gone, bed.subject(), {"n": 5}, origin=WriteOrigin(consumer="c"))

    with bound_caller_identity("a"):
        rows, counts = await bed.svc.list_pending_saves(status=None, limit=50, before=None)
        assert ([row.id for row in rows], counts) == ([row_id], {"failed": 1})
        assert (await bed.svc.retry_pending_save(row_id)).requeued
        kept = await bed.svc.read(bed.state, bed.subject())
        assert kept is not None
        assert kept.data == {"n": 1}

    with bound_caller_identity("b"):
        own = await bed.svc.read(gone, bed.subject())
        assert own is not None
        assert own.data == {"n": 5}
    assert await bed.status(row_id) is None
    await bed.svc._store.remove_declarations([gone])


async def test_a_save_failed_in_its_calls_goes_with_its_state_s_delete(bed: OutboxBed, probe: ProbeKind) -> None:
    subject = bed.subject()
    row_id = await bed.enqueue(bed.write(subject, [{"op": "set", "path": ["n"], "value": 1}]), calls=(("echo", {}),))
    await bed.fail(row_id)
    await execute(
        "UPDATE state_outbox SET failed_phase = 'calls', records_applied_at = clock_timestamp() WHERE id = %s",
        (row_id,),
    )
    with pytest.raises(StatePendingSaveFailedError):
        await drain_subjects(bed.svc, [subject_key_of(subject)], deadline=monotonic() + 5)

    with deployment_caller():
        await bed.svc.delete_declaration(bed.state)

    assert await bed.status(row_id) is None
    await drain_subjects(bed.svc, [subject_key_of(subject)], deadline=monotonic() + 5)


async def test_a_save_of_no_state_is_served_to_who_acts_as_every_owner_alone(
    bed: OutboxBed,
    probe: ProbeKind,
    notified: list[tuple[str, NotificationSubject | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row_id = await bed.enqueue(calls=(("echo", {}),))
    dropped = await bed.enqueue(calls=(("echo", {}),))
    for failed in (row_id, dropped):
        await bed.fail(failed)
    every_role_reads_every_feature(monkeypatch)
    await bed.svc._store.write_declaration_ownership(bed.state, StateOwnership(owner="a"))

    with bound_caller_identity("a"):
        rows, counts = await bed.svc.list_pending_saves(status=None, limit=50, before=None)
        assert (rows, counts) == ([], {})
        assert await bed.svc.get_pending_save(row_id) is None
        assert not (await bed.svc.retry_pending_save(row_id)).requeued
        assert await bed.svc.discard_pending_save(row_id, principal="a") is None
    assert await bed.status(row_id) == "failed"

    with execution_identity_scope(INTERNAL_PRINCIPAL):
        rows, counts = await bed.svc.list_pending_saves(status="failed", limit=50, before=None)
        assert {row_id, dropped} <= {row.id for row in rows}
        assert counts["failed"] >= 2
        assert (await bed.svc.get_pending_save(row_id)) is not None
        assert (await bed.svc.retry_pending_save(row_id)).requeued
        assert (await bed.svc.discard_pending_save(dropped, principal=None)) is not None
    assert await bed.status(dropped) is None
