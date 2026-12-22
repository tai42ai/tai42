"""A failed hook run's notice is the platform's: no owner, no key, about the hook and read by its owner."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.channels import notifications_sink
from tai42_skeleton.channels.notifications_sink import NotificationSubject
from tai42_skeleton.hooks.managers.base_hooks_manager import HOOK_DOOR
from tai42_skeleton.hooks.runs import loud, runtime
from tai42_skeleton.hooks.runs.metrics import hook_run_metrics
from tai42_skeleton.hooks.runs.models import HookRun


def _failed(hook: str = "nightly") -> HookRun:
    return HookRun(
        id="r-1",
        topic="t",
        hook=hook,
        payload={},
        status="failed",
        attempts=3,
        next_attempt_at=0.0,
        created_at=0.0,
        door=HOOK_DOOR.name,
    )


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _record(message: str, *args: Any, **kwargs: Any) -> None:
        calls.append({"message": message, **kwargs})

    monkeypatch.setattr(notifications_sink, "record_notification", _record)
    return calls


def _hooks_on_topic(monkeypatch: pytest.MonkeyPatch, hooks: dict[str, Any]) -> None:
    async def _list_hooks_by_topic(topic: str) -> dict[str, Any]:
        assert topic == "t"
        return hooks

    monkeypatch.setattr(runtime, "manager", lambda: SimpleNamespace(list_hooks_by_topic=_list_hooks_by_topic))


async def test_the_notice_is_about_the_hook_and_names_its_owner_at_the_write(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    _hooks_on_topic(monkeypatch, {"nightly": SimpleNamespace(owner="carol")})

    await loud.notify_failed_run("a hook run failed", _failed())

    assert written == [
        {"message": "a hook run failed", "subject": NotificationSubject.record("hooks", "nightly", owner="carol")}
    ]


async def test_a_hook_removed_since_its_run_names_no_owner(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    _hooks_on_topic(monkeypatch, {})

    await loud.notify_failed_run("a hook run failed", _failed())

    assert written[0]["subject"] == NotificationSubject.record("hooks", "nightly", owner=None)


async def test_a_hooks_read_that_raises_still_writes_the_notice_about_the_hook_with_no_owner(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    async def _unreachable(topic: str) -> dict[str, Any]:
        raise ConnectionError("hooks store unreachable")

    monkeypatch.setattr(runtime, "manager", lambda: SimpleNamespace(list_hooks_by_topic=_unreachable))
    lookups = hook_run_metrics().notice_reader_lookup_failures
    before = lookups._value.get()

    with caplog.at_level(logging.ERROR, logger=loud.__name__):
        await loud.notify_failed_run("a hook run failed", _failed())

    assert written == [
        {"message": "a hook run failed", "subject": NotificationSubject.record("hooks", "nightly", owner=None)}
    ]
    assert "the owner of hook 'nightly' could not be read for the notice of failed hook run r-1" in caplog.text
    assert "hooks store unreachable" in caplog.text
    assert lookups._value.get() == before + 1
