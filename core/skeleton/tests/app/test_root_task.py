"""A root task starts in a fresh context, inheriting no ambient scope of its spawner, and may be held to its end."""

from __future__ import annotations

import asyncio
import contextvars
import logging

import pytest
from tai42_kit.time_testing import poll_until

from tai42_skeleton.app.root_task import spawn_held_root_task, spawn_root_task

logger = logging.getLogger("held-root")

_VAR: contextvars.ContextVar[str] = contextvars.ContextVar("root_task_var", default="default")


async def test_spawn_root_task_runs_in_a_fresh_context() -> None:
    # A fresh-root task reads the default of a contextvar the spawner set; an ordinary
    # ``create_task`` copies the spawner's context and reads the set value. The contrast is
    # the whole point of the helper.
    seen: dict[str, str] = {}

    async def _body(key: str) -> None:
        seen[key] = _VAR.get()

    token = _VAR.set("spawner-value")
    try:
        root = spawn_root_task(_body("root"))
        copied = asyncio.create_task(_body("copied"))
        await asyncio.gather(root, copied)
    finally:
        _VAR.reset(token)

    assert seen["root"] == "default"
    assert seen["copied"] == "spawner-value"


async def test_spawn_root_task_forwards_the_name() -> None:
    async def _noop() -> None:
        return None

    task = spawn_root_task(_noop(), name="my-root")
    assert task.get_name() == "my-root"
    await task


async def test_a_held_root_task_is_held_until_it_ends_and_answers_its_result() -> None:
    held: set[asyncio.Task[str]] = set()

    async def _read() -> str:
        return _VAR.get()

    token = _VAR.set("spawner-value")
    try:
        task = spawn_held_root_task(_read(), held=held, logger=logger, failure="failed", name="held-read")
    finally:
        _VAR.reset(token)

    assert held == {task}
    assert task.get_name() == "held-read"
    assert await task == "default"
    await asyncio.sleep(0)
    assert held == set()


async def test_a_held_root_task_s_failure_is_logged_in_its_caller_s_words(caplog: pytest.LogCaptureFixture) -> None:
    held: set[asyncio.Task[None]] = set()

    async def _fail() -> None:
        raise ValueError("no widget")

    spawn_held_root_task(_fail(), held=held, logger=logger, failure="reading %s failed", failure_args=("widget-1",))
    await poll_until(lambda: not held)

    [logged] = caplog.records
    assert (logged.name, logged.levelno, logged.getMessage()) == (
        "held-root",
        logging.ERROR,
        "reading widget-1 failed",
    )
    assert logged.exc_info is not None
    assert str(logged.exc_info[1]) == "no widget"


async def test_a_cancelled_held_root_task_is_let_go_and_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    held: set[asyncio.Task[None]] = set()
    task = spawn_held_root_task(asyncio.sleep(3600), held=held, logger=logger, failure="failed")
    await asyncio.sleep(0)
    task.cancel()
    await poll_until(lambda: not held)

    assert caplog.records == []
