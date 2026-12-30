"""The read-side drains on real Postgres: a pending save lands before its subject is read; a held one refuses loudly.

Covers the record reads and writes, a lock held past the timeout, a save held behind a failed one,
every whole-state scan's raise/skip/count rule, the records a retention prune keeps, the re-declare guard
counting held saves, those held for a reply's outcome among them, the refusal of a delete
or a re-declare for a save its drain did not count, the write history, and the erase drain the conversation
reset's forget runs on the subjects it clears.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from tai42_contract.states.errors import (
    DeclarationInUseError,
    SchemaNarrowsError,
    StatePendingSaveFailedError,
    StatePendingSaveTimeoutError,
    SubjectFoldError,
)
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument, WriteOrigin
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.metrics import outbox_metrics

from ..._fakes.caller_identity import deployment_caller
from ..conftest import REAL_POSTGRES_FIXTURES
from .conftest import OutboxBed, execute, hold_on_outcome, mark_write, new_turn, on_turn, set_states_env

pytestmark = [
    pytest.mark.integration,
    REAL_POSTGRES_FIXTURES,
]

_ORIGIN = WriteOrigin(consumer="c")


def _set(field: str, value: Any) -> dict[str, Any]:
    return {"op": "set", "path": [field], "value": value}


async def _held_pair(bed: OutboxBed) -> tuple[int, int]:
    """Save 1 failed on subject A; save 2 pending on A and B (held behind save 1)."""
    failed, held = await bed.enqueue_together(
        [bed.write(bed.subject("A"), [_set("n", 1)])],
        [bed.write(bed.subject("A"), [_set("n", 2)]), bed.write(bed.subject("B"), [_set("n", 3)])],
    )
    await bed.fail(failed)
    return failed, held


async def test_a_read_with_a_pending_save_applies_it_first(bed: OutboxBed) -> None:
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 4)]))
    record = await bed.svc.read(bed.state, bed.subject())
    assert record is not None
    assert record.data == {"n": 4}
    assert await bed.status(row) is None


async def test_a_read_on_a_failed_save_raises_naming_it(bed: OutboxBed) -> None:
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 4)]))
    await bed.fail(row)
    with pytest.raises(StatePendingSaveFailedError, match=f"has a failed pending save {row}; an operator") as raised:
        await bed.svc.read(bed.state, bed.subject())
    assert raised.value.extra == {"save_id": str(row)}


async def test_a_lock_held_past_the_drain_timeout_raises_the_timeout(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.5", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    row = await bed.enqueue(bed.write(bed.subject(), [_set("n", 4)]))
    key = record_key(bed.state, bed.subject())
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as holder,
        holder.transaction(),
    ):
        await holder.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
        with pytest.raises(StatePendingSaveTimeoutError, match=f"still has pending save {row} after 0.5s") as raised:
            await bed.svc.read(bed.state, bed.subject())
    assert raised.value.extra == {"save_id": str(row)}
    assert await bed.status(row) == "pending"


async def test_a_read_on_a_subject_held_behind_a_failed_save_raises_at_once(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    failed, held = await _held_pair(bed)
    with pytest.raises(StatePendingSaveFailedError) as raised:
        await bed.svc.read(bed.state, bed.subject("B"))
    assert f"has pending save {held} held behind failed pending save {failed}" in str(raised.value)
    assert raised.value.extra == {"save_id": str(failed)}


async def test_the_write_history_includes_a_pending_save_and_refuses_on_a_held_subject(bed: OutboxBed) -> None:
    await bed.enqueue(bed.write(bed.subject("A"), [_set("n", 1)]))
    page = await bed.svc.writes(bed.state, bed.subject("A"))
    assert [item.paths for item in page.items] == [[["n"]]]
    failed = await bed.enqueue(bed.write(bed.subject("B"), [_set("n", 1)]))
    await bed.fail(failed)
    with pytest.raises(StatePendingSaveFailedError, match=f"failed pending save {failed}"):
        await bed.svc.writes(bed.state, bed.subject("B"))


@pytest.mark.parametrize("door", ["fold", "erase", "delete_declaration", "restore", "backup export"])
async def test_the_identity_and_whole_state_doors_refuse_on_a_held_save(bed: OutboxBed, door: str) -> None:
    failed, _held = await _held_pair(bed)

    async def _through_the_door() -> None:
        if door == "fold":
            await bed.svc.fold(bed.state, bed.subject("B"), bed.subject("C"), "merge", origin=_ORIGIN)
        elif door == "erase":
            await bed.svc.erase(bed.state, bed.subject("A"), origin=_ORIGIN)
        elif door == "delete_declaration":
            await bed.svc.delete_declaration(bed.state)
        else:
            await bed.svc.drain_pending_saves(bed.state, held="raise", scan=door)

    with pytest.raises(StatePendingSaveFailedError, match=f"failed pending save {failed}"):
        await _through_the_door()


async def test_a_fold_refuses_a_save_enqueued_after_its_drain(bed: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.states.service import records as records_mod

    real_drain = records_mod.drain_records

    async def _drain_then_enqueue(service: Any, keys: Any, deadline: float) -> None:
        await real_drain(service, keys, deadline)
        await bed.enqueue(bed.write(bed.subject("B"), [_set("n", 9)]))

    monkeypatch.setattr(records_mod, "drain_records", _drain_then_enqueue)
    with pytest.raises(SubjectFoldError, match="has a pending save; retry the fold"):
        await bed.svc.fold(bed.state, bed.subject("B"), bed.subject("C"), "merge", origin=_ORIGIN)


async def test_the_skipping_scans_serve_committed_data_and_name_the_held_saves(
    bed: OutboxBed, caplog: pytest.LogCaptureFixture
) -> None:
    await bed.svc.replace(bed.state, bed.subject("C"), {"n": 1}, origin=_ORIGIN)
    failed, held = await _held_pair(bed)
    clean = await bed.enqueue(bed.write(bed.subject("D"), [_set("n", 5)]))
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.states.outbox.drain"):
        page = await bed.svc.list_subjects(bed.state)
        found = await bed.svc.search(bed.state, {"n": 5})
        stats = await bed.svc.stats(bed.state)
    # The un-held save was applied first (help-along); the held ones are named, not applied.
    assert await bed.status(clean) is None
    assert {s["subject"]["key"] for s in page["subjects"]} == {"C", "D"}
    assert [m["subject"]["key"] for m in found["matches"]] == ["D"]
    assert stats["records"] == 2
    held_ids = {(h["save_id"], h["held_by"]) for h in page["held"]}
    assert held_ids == {(str(failed), str(failed)), (str(held), str(failed))}
    assert found["held"] == page["held"] == stats["held"]
    assert f"list_subjects on state {bed.state!r} skipped 2 subject(s) held by pending save(s) ['{failed}']" in (
        caplog.text
    )


async def test_retention_keeps_a_held_subjects_record_and_names_the_held_save(bed: OutboxBed) -> None:
    await bed.svc.replace(bed.state, bed.subject("A"), {"n": 1}, origin=_ORIGIN)
    await bed.svc.replace(bed.state, bed.subject("Z"), {"n": 1}, origin=_ORIGIN)
    failed = await bed.enqueue(bed.write(bed.subject("A"), [_set("n", 2)]))
    await bed.fail(failed)
    await execute("UPDATE state_declarations SET retention_days = 1 WHERE name = %s", (bed.state,))
    await execute("UPDATE state_records SET updated_at = now() - interval '3 days' WHERE state = %s", (bed.state,))
    result = await bed.svc.prune_expired()
    assert result.pruned.get(bed.state) == 1
    assert [(h.save_id, h.held_by) for h in result.held if h.save_id == str(failed)] == [(str(failed), str(failed))]
    kept = await execute("SELECT subject_key FROM state_records WHERE state = %s", (bed.state,))
    assert kept == [("A",)]


async def _expire_records(state: str) -> None:
    await execute("UPDATE state_declarations SET retention_days = 1 WHERE name = %s", (state,))
    await execute("UPDATE state_records SET updated_at = now() - interval '3 days' WHERE state = %s", (state,))


@pytest.mark.parametrize("key", ["late", 'q"\\/\n\x01\x7fé\U0001f600 x'], ids=["plain", "escaped"])
async def test_retention_keeps_the_record_a_save_enqueued_after_its_drains_writes(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    await bed.svc.replace(bed.state, bed.subject(key), {"n": 5, "note": "old"}, origin=_ORIGIN)
    await bed.svc.replace(bed.state, bed.subject("gone"), {"n": 5}, origin=_ORIGIN)
    await _expire_records(bed.state)
    real_prune = bed.svc._store.prune_expired

    async def _enqueue_then_prune(*args: Any, **kwargs: Any) -> Any:
        await bed.enqueue(bed.write(bed.subject(key), [_set("n", 1)]))
        return await real_prune(*args, **kwargs)

    monkeypatch.setattr(bed.svc._store, "prune_expired", _enqueue_then_prune)
    result = await bed.svc.prune_expired()
    assert result.pruned.get(bed.state) == 1
    assert result.held == []
    record = await bed.svc.read(bed.state, bed.subject(key))
    assert record is not None
    assert record.data == {"n": 1, "note": "old"}
    assert await bed.svc.read(bed.state, bed.subject("gone")) is None


async def test_retention_inside_a_turn_keeps_the_record_the_turns_own_held_write_writes(marks: OutboxBed) -> None:
    await marks.svc.replace(marks.state, marks.subject(), {"m": {"n": 7}}, origin=_ORIGIN)
    await _expire_records(marks.state)
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    with on_turn(turn):
        result = await marks.svc.prune_expired()
    assert marks.state not in result.pruned
    await outcome_mod.release_outcome_writes(turn, "delivered")
    record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"m": {"note": "asked:delivered", "n": 8}}


_TEMPLATE = {
    "name": "",
    "schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
}


async def test_attach_and_declarations_update_proceed_and_return_the_held_saves(
    bed: OutboxBed, caplog: pytest.LogCaptureFixture
) -> None:
    failed, held = await _held_pair(bed)
    template = "tpl-" + bed.state.replace("_", "-")
    with deployment_caller():
        await bed.svc.put_template(StateTemplateDocument.model_validate({**_TEMPLATE, "name": template}), replace=False)
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.states.service.schema_change"):
        attached = await bed.svc.attach(bed.state, template, AttachBody(path=["t"]))
        updated = await bed.svc.update_attachment_declarations(bed.state, template, {})
    assert {(h.save_id, h.held_by) for h in attached.held} == {(str(failed), str(failed)), (str(held), str(failed))}
    assert attached.held == updated
    assert attached.migrated is None
    accepted = [record.getMessage() for record in caplog.records]
    assert len(accepted) == 2
    assert all(f"of state {bed.state!r} accepted with 2 subject(s) held" in message for message in accepted)
    await execute("DELETE FROM state_attachments WHERE state = %s", (bed.state,))
    await execute("DELETE FROM state_templates WHERE name = %s", (template,))


# -- the re-declare guard ----------------------------------------------------------------------------


def _decl(bed: OutboxBed, note: Any, kinds: list[str] | None = None) -> StateDeclaration:
    return StateDeclaration(
        name=bed.state,
        schema={"type": "object", "properties": {"n": {"type": "integer"}, "note": note}},
        subject_kinds=kinds or ["thread", "case"],
        default_subject_kind="thread",
    )


async def _held_note_save(bed: OutboxBed, *, behind: bool) -> int:
    """A held save whose subject thread/t-1 projects ``{"note": "text"}``; ``behind`` holds it behind a failed one."""
    await bed.svc.put_declaration(_decl(bed, {"type": "string"}))
    if not behind:
        row = await bed.enqueue(bed.write(bed.subject("t-1"), [_set("note", "text")]))
        await bed.fail(row)
        return row
    failed, held = await bed.enqueue_together(
        [bed.write(bed.subject("other"), [_set("n", 1)])],
        [bed.write(bed.subject("other"), [_set("n", 2)]), bed.write(bed.subject("t-1"), [_set("note", "text")])],
    )
    await bed.fail(failed)
    return held


async def test_a_pending_save_lands_before_the_guard_counts_its_records(bed: OutboxBed) -> None:
    await bed.svc.put_declaration(_decl(bed, {"type": "string"}, ["thread", "case"]))
    await bed.enqueue(bed.write(bed.subject("t-1"), [_set("note", "text")]))
    with pytest.raises(DeclarationInUseError, match=r"still has records under subject kind\(s\) \['thread'\]"):
        await bed.svc.put_declaration(
            StateDeclaration(
                name=bed.state,
                schema={"type": "object", "properties": {"n": {"type": "integer"}, "note": {"type": "string"}}},
                subject_kinds=["case"],
                default_subject_kind="case",
            )
        )
    with pytest.raises(SchemaNarrowsError):
        await bed.svc.put_declaration(_decl(bed, {"type": "integer"}))


@pytest.mark.parametrize("behind", [False, True])
async def test_a_held_saves_records_are_counted_by_the_re_declare_guard(bed: OutboxBed, behind: bool) -> None:
    held = await _held_note_save(bed, behind=behind)
    with pytest.raises(DeclarationInUseError, match="whose document the schema of the re-declare refuses") as refused:
        await bed.svc.put_declaration(_decl(bed, {"type": "integer"}))
    assert f"save {held}, subject thread/t-1" in str(refused.value)
    extra = refused.value.extra
    assert extra is not None
    assert str(held) in {h["save_id"] for h in extra["held"]}
    stored = await bed.svc.get_declaration(bed.state)
    assert stored is not None
    assert isinstance(stored.schema_, dict)
    assert stored.schema_["properties"]["note"] == {"type": "string"}
    with pytest.raises(DeclarationInUseError, match=r"writing subject kind\(s\) \['thread'\]"):
        await bed.svc.put_declaration(
            StateDeclaration(
                name=bed.state,
                schema={"type": "object", "properties": {"n": {"type": "integer"}, "note": {"type": "string"}}},
                subject_kinds=["case"],
                default_subject_kind="case",
            )
        )
    saved = await bed.svc.put_declaration(_decl(bed, {"type": ["integer", "string"]}))
    assert str(held) in {h.save_id for h in saved.held}
    assert any(s.key == "t-1" for h in saved.held for s in h.subjects)


async def test_a_held_save_refuses_a_migration_even_where_its_document_would_fit(bed: OutboxBed) -> None:
    held = await _held_note_save(bed, behind=False)
    await bed.svc.replace(bed.state, bed.subject("t-2"), {"n": 1}, origin=_ORIGIN)
    before = await bed.svc.get_declaration(bed.state)
    migration = StateMigration(program=".n |= . + 1")
    with pytest.raises(DeclarationInUseError, match="retry or discard them before migrating the state") as refused:
        await bed.svc.put_declaration(_decl(bed, {"type": "string"}), migration=migration)
    extra = refused.value.extra
    assert extra is not None
    assert [h["save_id"] for h in extra["held"]] == [str(held)]
    assert await bed.svc.get_declaration(bed.state) == before
    record = await bed.svc.read(bed.state, bed.subject("t-2"))
    assert record is not None
    assert record.data == {"n": 1}
    assert await bed.svc.list_migrations(bed.state) == []


async def test_a_widening_re_declare_then_a_retry_applies_the_held_save(bed: OutboxBed) -> None:
    held = await _held_note_save(bed, behind=False)
    await bed.svc.put_declaration(_decl(bed, {"type": ["integer", "string"]}))
    outcome = await bed.svc.retry_pending_save(held)
    assert outcome.requeued is True
    assert outcome.row is None
    record = await bed.svc.read(bed.state, bed.subject("t-1"))
    assert record is not None
    assert record.data == {"note": "text"}


async def test_an_attachment_a_held_save_writes_under_is_not_taken_back(bed: OutboxBed) -> None:
    template = "tpl-" + bed.state.replace("_", "-")
    closed = {"type": "object", "properties": {"n": {"type": "integer"}}, "additionalProperties": False}
    await bed.svc.put_declaration(_decl(bed, {}).model_copy(update={"schema_": closed}))
    await bed.svc.replace(bed.state, bed.subject("c-1", target_name="b"), {"n": 1}, origin=_ORIGIN)
    with deployment_caller():
        await bed.svc.put_template(StateTemplateDocument.model_validate({**_TEMPLATE, "name": template}), replace=False)
    await bed.svc.attach(bed.state, template, AttachBody(path=["t"]))
    held = await bed.enqueue(bed.write(bed.subject("t-1"), [_set("t", {})]))
    await bed.fail(held)
    with pytest.raises(DeclarationInUseError, match=f"schema of the take-back of template .* refuses .save {held},"):
        await bed.svc.take_back_attachment(bed.state, template)
    assert len(await bed.svc.list_attachments(bed.state)) == 1
    await execute("DELETE FROM state_attachments WHERE state = %s", (bed.state,))
    await execute("DELETE FROM state_templates WHERE name = %s", (template,))


async def test_a_widening_re_declare_is_accepted_beside_committed_records(bed: OutboxBed) -> None:
    held = await _held_note_save(bed, behind=False)
    await bed.svc.replace(bed.state, bed.subject("c-1", target_name="b"), {"n": 1}, origin=_ORIGIN)
    saved = await bed.svc.put_declaration(_decl(bed, {"type": ["integer", "string"]}))
    assert str(held) in {h.save_id for h in saved.held}


async def test_a_save_enqueued_between_the_drain_and_the_guard_refuses_the_re_declare(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.states.service import declarations as declarations_mod

    await bed.svc.put_declaration(_decl(bed, {"type": "string"}))
    real_drain = declarations_mod.drain_state
    rows: list[int] = []

    async def _drain_then_enqueue(*args: Any, **kwargs: Any) -> Any:
        out = await real_drain(*args, **kwargs)
        rows.append(await bed.enqueue(bed.write(bed.subject("late"), [_set("n", 1)])))
        return out

    monkeypatch.setattr(declarations_mod, "drain_state", _drain_then_enqueue)
    with pytest.raises(DeclarationInUseError, match=r"not applied yet; retry the re-declare once they are applied"):
        await bed.svc.put_declaration(_decl(bed, {"type": ["integer", "string"]}))
    assert str(rows[0]) in str(await _message_of(bed))


async def test_a_save_enqueued_between_the_drain_and_the_delete_refuses_the_delete(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.states.service import declarations as declarations_mod

    real_drain = declarations_mod.drain_state
    rows: list[int] = []

    async def _drain_then_enqueue(*args: Any, **kwargs: Any) -> Any:
        out = await real_drain(*args, **kwargs)
        rows.append(await bed.enqueue(bed.write(bed.subject("late"), [_set("n", 1)])))
        return out

    with monkeypatch.context() as patched:
        patched.setattr(declarations_mod, "drain_state", _drain_then_enqueue)
        with pytest.raises(DeclarationInUseError) as raised:
            await bed.svc.delete_declaration(bed.state)
    assert str(raised.value) == (
        f"state {bed.state!r} has pending save(s) {rows} not applied yet; retry the delete once they are applied"
    )
    record = await bed.svc.read(bed.state, bed.subject("late"))
    assert record is not None
    assert record.data == {"n": 1}
    await bed.svc.delete_declaration(bed.state)
    assert await execute("SELECT name FROM state_declarations WHERE name = %s", (bed.state,)) == []


@pytest.mark.parametrize("act", ["delete", "re-declare"])
async def test_a_turns_own_held_write_refuses_its_delete_and_its_re_declare_until_it_is_applied(
    marks: OutboxBed, act: str
) -> None:
    async def _act() -> None:
        if act == "delete":
            await marks.svc.delete_declaration(marks.state)
        else:
            await marks.svc.put_declaration(_decl(marks, {"type": ["integer", "string"]}))

    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    with on_turn(turn), pytest.raises(DeclarationInUseError) as raised:
        await _act()
    assert str(raised.value) == (
        f"state {marks.state!r} has pending save(s) [{row}] not applied yet; retry the {act} once they are applied"
    )
    await outcome_mod.release_outcome_writes(turn, "delivered")
    record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"m": {"note": "asked:delivered", "n": 1}}
    with on_turn(turn):
        await _act()


async def _message_of(bed: OutboxBed) -> str:
    rows = await execute("SELECT id FROM state_outbox WHERE states @> ARRAY[%s]::text[]", (bed.state,))
    return str([r[0] for r in rows])


# -- a save awaiting its reply's outcome -----------------------------------------------------------


async def test_a_read_waits_for_a_held_outcome_and_serves_its_mark_once_released(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_POLL_SECONDS="0.02")
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    reader = asyncio.create_task(marks.svc.read(marks.state, marks.subject()))
    await asyncio.sleep(0.2)
    assert not reader.done()
    await outcome_mod.release_outcome_writes(turn, "delivered")
    record = await asyncio.wait_for(reader, WAIT_TIMEOUT_S)
    assert record is not None
    assert record.data == {"m": {"note": "asked:delivered", "n": 1}}


async def test_a_read_on_a_held_outcome_past_the_deadline_times_out_naming_it(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    with pytest.raises(StatePendingSaveTimeoutError, match=f"pending save {row} after 0.3s"):
        await marks.svc.read(marks.state, marks.subject())


async def test_a_read_that_times_out_is_counted_with_the_time_it_waited(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    await hold_on_outcome(marks, new_turn(), mark_write(marks))
    metrics = outbox_metrics()
    waits, seconds = metrics.drain_waits.labels("read"), metrics.drain_wait_seconds.labels("read")
    before = (waits._value.get(), seconds._sum.get())
    with pytest.raises(StatePendingSaveTimeoutError):
        await marks.svc.read(marks.state, marks.subject())
    assert waits._value.get() == before[0] + 1
    assert seconds._sum.get() >= before[1] + 0.3


async def test_a_skipping_scan_names_a_save_still_awaiting_its_outcome_past_the_deadline(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    page = await marks.svc.list_subjects(marks.state)
    assert [(h["save_id"], h["held_by"]) for h in page["held"]] == [(str(row), str(row))]


async def test_the_erase_drain_names_a_save_still_awaiting_its_outcome_past_the_deadline(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    lines = await marks.svc.drain_saves_for_erase("tool", "relay", [("thread", "t1")])
    assert lines == [
        f"pending state save {row} holds up work under target tool/relay until its reply's outcome is known"
    ]


async def test_the_erase_drain_names_a_save_that_parks_during_the_wait(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_POLL_SECONDS="0.02")
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s", (turn,))
    erasing = asyncio.create_task(marks.svc.drain_saves_for_erase("tool", "relay", [("thread", "t1")]))
    await asyncio.sleep(0.2)
    assert not erasing.done()
    assert await outcome_mod.park_outcome_writes(turn) == 1
    assert await asyncio.wait_for(erasing, WAIT_TIMEOUT_S) == [
        f"pending state save {row} under target tool/relay holds writes of a parked turn until the turn sends its "
        "reply; an operator may discard it"
    ]


async def test_the_erase_drain_names_a_save_put_back_under_a_new_id_during_the_wait(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The wait looks again only after the save has both parked and been put back.
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_POLL_SECONDS="1")
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s", (turn,))
    erasing = asyncio.create_task(marks.svc.drain_saves_for_erase("tool", "relay", [("thread", "t1")]))
    await asyncio.sleep(0.2)
    assert not erasing.done()
    assert await outcome_mod.park_outcome_writes(turn) == 1
    assert await outcome_mod.rearm_outcome_writes(turn) == 1
    [(put_back,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s", (turn,))
    assert put_back != row
    assert await asyncio.wait_for(erasing, WAIT_TIMEOUT_S) == [
        f"pending state save {put_back} holds up work under target tool/relay until its reply's outcome is known"
    ]


# -- the erase drain (the conversation reset's forget) ---------------------------------------------


async def test_the_erase_drain_applies_a_pending_save_under_the_target(bed: OutboxBed) -> None:
    subject = bed.subject("t-1", target_kind="tool", target_name=f"T{bed.state}")
    row = await bed.enqueue(bed.write(subject, [_set("n", 1)]))
    lines = await bed.svc.drain_saves_for_erase("tool", f"T{bed.state}", [("thread", "t-1")])
    assert lines == []
    assert await bed.status(row) is None
    assert await execute("SELECT count(*) FROM state_records WHERE target_name = %s", (f"T{bed.state}",)) == [(1,)]


async def test_the_erase_drain_names_a_failed_save_under_the_target(bed: OutboxBed) -> None:
    name = f"T{bed.state}"
    row = await bed.enqueue(bed.write(bed.subject("t-1", target_kind="tool", target_name=name), [_set("n", 1)]))
    await bed.fail(row)
    lines = await bed.svc.drain_saves_for_erase("tool", name, [("thread", "t-1")])
    assert lines == [
        f"failed pending state save {row} holds up work under target tool/{name}; an operator must retry or discard it"
    ]


async def test_the_erase_drain_names_the_failed_save_a_pending_one_is_held_behind(bed: OutboxBed) -> None:
    name = f"T{bed.state}"
    subject = bed.subject("t-1", target_kind="tool", target_name=name)
    older, newer = await bed.enqueue_together(
        [bed.write(subject, [_set("n", 1)])], [bed.write(subject, [_set("n", 2)])]
    )
    await bed.fail(older)
    lines = await bed.svc.drain_saves_for_erase("tool", name, [("thread", "t-1")])
    line = (
        f"failed pending state save {older} holds up work under target tool/{name}; "
        "an operator must retry or discard it"
    )
    assert lines == [line]
    assert await bed.status(newer) == "pending"


async def test_the_erase_drain_names_a_failed_save_that_writes_only_under_another_target(bed: OutboxBed) -> None:
    name = f"T{bed.state}"
    elsewhere = bed.subject("elsewhere", target_kind="tool", target_name=f"O{bed.state}")
    here = bed.subject("t-1", target_kind="tool", target_name=name)
    older, newer = await bed.enqueue_together(
        [bed.write(elsewhere, [_set("n", 1)])],
        [bed.write(elsewhere, [_set("n", 2)]), bed.write(here, [_set("n", 3)])],
    )
    await bed.fail(older)
    lines = await bed.svc.drain_saves_for_erase("tool", name, [("thread", "t-1")])
    assert lines == [
        f"failed pending state save {older} holds up work under target tool/{name}; "
        "an operator must retry or discard it"
    ]
    assert await bed.status(newer) == "pending"


async def test_the_erase_drain_names_a_pending_save_its_apply_fails(bed: OutboxBed) -> None:
    name = f"T{bed.state}"
    async with bed.svc.open_unit() as unit:
        await unit.stage([bed.write(bed.subject("t-1", target_kind="tool", target_name=name), [_set("n", 1)])])
        # The state narrows while the write is still staged, so the save's apply refuses it.
        await bed.svc.put_declaration(
            StateDeclaration(
                name=bed.state,
                schema={"type": "object", "properties": {"n": {"type": "string"}}},
                subject_kinds=["thread"],
                default_subject_kind="thread",
            )
        )
        row = int((await unit.commit()).outbox_id or 0)
    lines = await bed.svc.drain_saves_for_erase("tool", name, [("thread", "t-1")])
    assert lines == [
        f"failed pending state save {row} holds up work under target tool/{name}; an operator must retry or discard it"
    ]
    assert await bed.status(row) == "failed"


async def test_the_erase_drain_waits_for_running_calls_then_names_them_past_the_deadline(
    bed: OutboxBed, monkeypatch: pytest.MonkeyPatch, probe: Any
) -> None:
    from tai42_contract.states.models import StateContext, SubjectCandidates

    from tai42_skeleton.states.context import state_context

    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.4", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    name = f"T{bed.state}"
    ctx = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="tool", target_name=name, by_kind={"thread": "t-1"}),
        thread=None,
    )
    with state_context(ctx):
        row = await bed.enqueue(calls=(("echo", {}),))
    await execute("UPDATE state_outbox SET status = 'running', claimed_by = 'other' WHERE id = %s", (row,))
    lines = await bed.svc.drain_saves_for_erase("tool", name, [("thread", "t-1")])
    assert lines == [f"pending state save {row} under target tool/{name} is still running its deferred calls"]

    async def _finish_soon() -> None:
        await asyncio.sleep(0.1)
        await execute("DELETE FROM state_outbox WHERE id = %s", (row,))

    finisher = asyncio.create_task(_finish_soon())
    assert await bed.svc.drain_saves_for_erase("tool", name, [("thread", "t-1")]) == []
    await finisher


async def test_the_erase_drain_leaves_a_parked_or_failed_save_on_another_subject_of_the_target(
    bed: OutboxBed,
) -> None:
    name = f"T{bed.state}"
    parked = await bed.enqueue(bed.write(bed.subject("t-2", target_kind="tool", target_name=name), [_set("n", 1)]))
    await execute("UPDATE state_outbox SET status = 'parked' WHERE id = %s", (parked,))
    failed = await bed.enqueue(bed.write(bed.subject("t-3", target_kind="tool", target_name=name), [_set("n", 1)]))
    await bed.fail(failed)
    own = await bed.enqueue(bed.write(bed.subject("t-1", target_kind="tool", target_name=name), [_set("n", 1)]))

    assert await bed.svc.drain_saves_for_erase("tool", name, [("thread", "t-1")]) == []
    assert (await bed.status(own), await bed.status(parked), await bed.status(failed)) == (None, "parked", "failed")


async def test_the_erase_drain_names_a_parked_save_on_a_subject_the_erase_clears_through_an_alias(
    bed: OutboxBed,
) -> None:
    name = f"T{bed.state}"
    alias, erased = (
        bed.subject("t-2", target_kind="tool", target_name=name),
        bed.subject("t-1", target_kind="tool", target_name=name),
    )
    parked = await bed.enqueue(bed.write(alias, [_set("n", 1)]))
    await execute("UPDATE state_outbox SET status = 'parked' WHERE id = %s", (parked,))
    await bed.svc.replace(bed.state, erased, {"n": 2}, origin=WriteOrigin(consumer="c"))
    await bed.svc.fold(bed.state, alias, erased, "switch", origin=WriteOrigin(consumer="c"))

    for subject in (alias, erased):
        assert await bed.svc.drain_saves_for_erase("tool", name, [("thread", subject.key)]) == [
            f"pending state save {parked} under target tool/{name} holds writes of a parked turn until the turn "
            "sends its reply; an operator may discard it"
        ]


async def _parked_on(bed: OutboxBed, subject: Any) -> int:
    row_id = await bed.enqueue(bed.write(subject, [_set("n", 1)]))
    await execute("UPDATE state_outbox SET status = 'parked' WHERE id = %s", (row_id,))
    return row_id


async def test_the_erase_drain_on_an_alias_names_a_parked_save_on_its_canonical(bed: OutboxBed) -> None:
    name = f"T{bed.state}"
    canonical = bed.subject("t-1", target_kind="tool", target_name=name)
    erased = bed.subject("t-2", target_kind="tool", target_name=name)
    await bed.svc.replace(bed.state, canonical, {"n": 2}, origin=WriteOrigin(consumer="c"))
    parked = await _parked_on(bed, canonical)
    await bed.svc.fold(bed.state, erased, canonical, "switch", origin=WriteOrigin(consumer="c"))

    assert await bed.svc.drain_saves_for_erase("tool", name, [("thread", erased.key)]) == [
        f"pending state save {parked} under target tool/{name} holds writes of a parked turn until the turn "
        "sends its reply; an operator may discard it"
    ]


async def test_the_erase_drain_on_an_alias_names_a_parked_save_on_a_sibling_alias(bed: OutboxBed) -> None:
    name = f"T{bed.state}"
    canonical = bed.subject("t-1", target_kind="tool", target_name=name)
    erased = bed.subject("t-2", target_kind="tool", target_name=name)
    sibling = bed.subject("t-3", target_kind="tool", target_name=name)
    await bed.svc.replace(bed.state, canonical, {"n": 2}, origin=WriteOrigin(consumer="c"))
    parked = await _parked_on(bed, sibling)
    await bed.svc.fold(bed.state, sibling, canonical, "switch", origin=WriteOrigin(consumer="c"))
    await bed.svc.fold(bed.state, erased, canonical, "switch", origin=WriteOrigin(consumer="c"))

    assert await bed.svc.drain_saves_for_erase("tool", name, [("thread", erased.key)]) == [
        f"pending state save {parked} under target tool/{name} holds writes of a parked turn until the turn "
        "sends its reply; an operator may discard it"
    ]


# -- a schema change over a save held for its reply -------------------------------------------------


async def _held_for_reply(marks: OutboxBed, stage: str, monkeypatch: pytest.MonkeyPatch) -> int:
    """A save of two marks on ``t1`` awaiting its reply (``awaiting``), or released with it and then failed."""
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks), mark_write(marks, "again"))
    [(row,)] = await execute("SELECT id FROM state_outbox WHERE turn_id = %s AND status = 'awaiting_outcome'", (turn,))
    if stage == "failed":
        with monkeypatch.context() as undispatched:
            undispatched.setattr(outcome_mod, "dispatch_pending_save", AsyncMock())
            await outcome_mod.release_outcome_writes(turn, "delivered")
        await marks.fail(row)
    return row


@pytest.mark.parametrize("stage", ["awaiting", "failed"])
async def test_a_re_declare_dropping_a_kind_a_save_held_for_its_reply_writes_is_refused(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    row = await _held_for_reply(marks, stage, monkeypatch)
    before = await marks.svc.get_declaration(marks.state)
    with pytest.raises(DeclarationInUseError) as refused:
        await marks.svc.put_declaration(
            _decl(marks, {}).model_copy(update={"subject_kinds": ["case"], "default_subject_kind": "case"})
        )
    assert str(refused.value) == (
        f"state {marks.state!r} has held pending save(s) ['{row}'] writing subject kind(s) ['thread'] "
        f"(subjects ['thread/t1']); keep the kind(s), or discard the save(s)"
    )
    assert refused.value.extra == {
        "held": [{"save_id": str(row), "held_by": str(row), "subjects": [marks.subject().model_dump(mode="json")]}]
    }
    assert await marks.svc.get_declaration(marks.state) == before


@pytest.mark.parametrize("stage", ["awaiting", "failed"])
async def test_a_schema_change_beside_a_save_held_for_its_reply_names_its_subjects(
    marks: OutboxBed, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    set_states_env(monkeypatch, STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS="0.3", STATES_OUTBOX_DRAIN_POLL_SECONDS="0.05")
    row = await _held_for_reply(marks, stage, monkeypatch)
    narrow = {"type": "object", "properties": {"must": {"type": "string"}}, "required": ["must"]}
    saved = await marks.svc.put_declaration(_decl(marks, {}).model_copy(update={"schema_": narrow}))
    assert [(h.save_id, h.subjects) for h in saved.held] == [(str(row), [marks.subject()])]
    assert f"accepted with 1 subject(s) held by pending save(s) ['{row}']" in caplog.text
    if stage == "awaiting":
        [(turn,)] = await execute("SELECT turn_id FROM state_outbox WHERE id = %s", (row,))
        await outcome_mod.release_outcome_writes(turn, "delivered")
    else:
        await marks.svc.retry_pending_save(row)
    with pytest.raises(StatePendingSaveFailedError, match=f"pending save {row}"):
        await marks.svc.read(marks.state, marks.subject())
    await marks.svc.put_declaration(_decl(marks, {}))
    await marks.svc.retry_pending_save(row)
    record = await marks.svc.read(marks.state, marks.subject())
    assert record is not None
    assert record.data == {"m": {"note": "again:delivered", "n": 2}}


async def test_a_re_declare_beside_a_parked_save_is_accepted_and_names_no_held_save(marks: OutboxBed) -> None:
    turn = new_turn()
    await hold_on_outcome(marks, turn, mark_write(marks))
    assert await outcome_mod.park_outcome_writes(turn) == 1
    saved = await marks.svc.put_declaration(
        _decl(marks, {}).model_copy(update={"subject_kinds": ["case"], "default_subject_kind": "case"})
    )
    assert saved.held == []
