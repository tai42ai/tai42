"""The loud path of a failed pending save, offline: the notice of the failure and the platform event.

A feed that cannot take the entry, and an event emit that raises, are each logged and the
failure goes on being reported; nothing is swallowed silently. A save staged in a run's scope
is a notice about that run, read by the principal and key of its runs-index row.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

import tai42_skeleton.runs.store as runs_store
from tai42_skeleton.channels import notifications_sink
from tai42_skeleton.channels.notifications_sink import NotificationSubject
from tai42_skeleton.hooks import cache as hooks_cache
from tai42_skeleton.interactions import settings as interactions_settings
from tai42_skeleton.states.outbox import apply as apply_mod
from tai42_skeleton.states.outbox import loud
from tai42_skeleton.states.outbox.metrics import outbox_metrics
from tai42_skeleton.states.outbox.models import OutboxRow

from ..runs.conftest import FakeRunIndexPg


def _failed_row(run_id: str | None = None) -> OutboxRow:
    return OutboxRow(
        id=11,
        status="failed",
        record_keys=[],
        subject_keys=['["agent","a","thread","t-1"]'],
        targets=[],
        states=["profile"],
        run_id=run_id,
        trace_id=None,
        parent_span_id=None,
        records=[],
        subjects=[],
        calls=[],
        calls_done=0,
        attempts=1,
        next_attempt_at=None,
        claimed_by=None,
        lease_until=None,
        last_error="ValueValidationError: refused",
        failed_phase="records",
        created_at=datetime.now(UTC),
        records_applied_at=None,
        failed_at=datetime.now(UTC),
    )


class _Hooks:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def on_event(self, *, topic: str, payload: dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("hooks store unreachable")
        self.events.append((topic, payload))


@pytest.fixture
def off_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(apply_mod, "on_serving_loop", lambda: False)


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, NotificationSubject | None]]:
    """The notices written to a configured feed, each with its subject."""
    written: list[tuple[str, NotificationSubject | None]] = []

    async def _record(message: str, *, subject: NotificationSubject | None = None) -> None:
        written.append((message, subject))

    monkeypatch.setattr(interactions_settings, "interactions_store_configured", lambda: True)
    monkeypatch.setattr(notifications_sink, "record_notification", _record)
    return written


@pytest.fixture
async def run_index(monkeypatch: pytest.MonkeyPatch) -> runs_store.PostgresRunIndexStore:
    """The runs index over an in-memory table, holding the key-bound run ``run-1`` of ``alice``."""
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")
    fake = FakeRunIndexPg()

    @asynccontextmanager
    async def _client_ctx(client_cls: Any, settings: Any = None, **kwargs: Any) -> AsyncIterator[FakeRunIndexPg]:
        yield fake

    monkeypatch.setattr(runs_store, "client_ctx", _client_ctx)
    store = runs_store.get_run_index_store()
    await store.insert_start(
        "run-1",
        kind="tool",
        door="mcp",
        principal="alice",
        key="k-alice",
        tool_name="greet",
        preset_name=None,
        preset_version=None,
        trace_id=None,
        interaction_id=None,
        started_at=datetime.now(UTC).isoformat(),
    )
    return store


async def test_a_failed_save_is_logged_written_to_the_feed_and_emitted(
    monkeypatch: pytest.MonkeyPatch,
    off_loop: None,
    feed: list[tuple[str, NotificationSubject | None]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    hooks = _Hooks()
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: hooks)
    with caplog.at_level(logging.ERROR, logger=loud.__name__):
        await loud.report_failed(_failed_row(), error_kind="validation")
    assert "pending save 11 failed in its records phase (run None" in caplog.text
    assert feed == [
        (
            "A pending state save failed; its subjects are held until it is retried or discarded. "
            "Save 11, run -, phase records: ValueValidationError: refused",
            None,
        )
    ]
    assert hooks.events == [
        (
            "states_outbox_save_failed",
            {
                "save_id": "11",
                "run_id": None,
                "phase": "records",
                "subject_keys": ['["agent","a","thread","t-1"]'],
                "error_kind": "validation",
                "error": "ValueValidationError: refused",
            },
        )
    ]


async def test_no_feed_configured_is_logged_and_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(interactions_settings, "interactions_store_configured", lambda: False)
    failures = outbox_metrics().notify_failures
    before = failures._value.get()
    with caplog.at_level(logging.ERROR, logger=loud.__name__):
        await loud.notify_failed_save("message", save_id=4, run_id=None)
    assert "no notification feed is configured to tell of failed pending save 4" in caplog.text
    assert failures._value.get() == before + 1


async def test_a_feed_write_that_raises_is_logged_and_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _record(message: str, *, subject: NotificationSubject | None = None) -> None:
        raise ConnectionError("feed store unreachable")

    monkeypatch.setattr(interactions_settings, "interactions_store_configured", lambda: True)
    monkeypatch.setattr(notifications_sink, "record_notification", _record)
    failures = outbox_metrics().notify_failures
    before = failures._value.get()
    with caplog.at_level(logging.ERROR, logger=loud.__name__):
        await loud.notify_failed_save("message", save_id=5, run_id=None)
    assert "the notice of failed pending save 5 could not be written" in caplog.text
    assert "feed store unreachable" in caplog.text
    assert failures._value.get() == before + 1


async def test_an_event_emit_that_raises_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    off_loop: None,
    feed: list[tuple[str, NotificationSubject | None]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: _Hooks(fail=True))
    with caplog.at_level(logging.WARNING, logger=loud.__name__):
        await loud.report_failed(_failed_row(), error_kind=None)
    assert "failed to emit 'states_outbox_save_failed' for pending save 11" in caplog.text


async def test_a_failed_save_staged_in_a_run_is_about_the_run_read_by_its_principal_and_key(
    monkeypatch: pytest.MonkeyPatch,
    off_loop: None,
    feed: list[tuple[str, NotificationSubject | None]],
    run_index: runs_store.PostgresRunIndexStore,
) -> None:
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: _Hooks())
    await loud.report_failed(_failed_row("run-1"), error_kind=None)
    [(message, subject)] = feed
    assert "Save 11, run run-1, phase records" in message
    assert subject == NotificationSubject.run("run-1", principal="alice", key="k-alice")


async def test_a_save_whose_run_the_index_no_longer_holds_is_about_the_run_with_no_reader_of_its_own(
    feed: list[tuple[str, NotificationSubject | None]], run_index: runs_store.PostgresRunIndexStore
) -> None:
    await loud.notify_failed_save("message", save_id=6, run_id="run-pruned")
    assert feed == [("message", NotificationSubject.run("run-pruned", principal=None, key=None))]


async def test_a_run_index_read_that_raises_still_writes_the_notice_about_the_run_with_no_reader_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    feed: list[tuple[str, NotificationSubject | None]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    @asynccontextmanager
    async def _unreachable(client_cls: Any, settings: Any = None, **kwargs: Any) -> AsyncIterator[None]:
        raise ConnectionError("runs index unreachable")
        yield

    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")

    monkeypatch.setattr(runs_store, "client_ctx", _unreachable)
    lookups = outbox_metrics().notice_reader_lookup_failures
    before = lookups._value.get()
    with caplog.at_level(logging.ERROR, logger=loud.__name__):
        await loud.notify_failed_save("message", save_id=7, run_id="run-1")
    assert feed == [("message", NotificationSubject.run("run-1", principal=None, key=None))]
    assert "the run run-1 could not be read for the notice of pending save 7" in caplog.text
    assert "runs index unreachable" in caplog.text
    assert lookups._value.get() == before + 1
