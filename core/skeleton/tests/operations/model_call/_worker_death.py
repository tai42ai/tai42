"""A worker that dies at one point of a drive: what it wrote stands, and nothing it would do after runs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest


class WorkerDiedError(BaseException):
    """The worker's end: nothing after it runs, and no handler of the platform catches it."""


def dies_once_written(monkeypatch: pytest.MonkeyPatch, redis: Any, written: Callable[[tuple[Any, ...]], bool]) -> None:
    """Let the worker die right after the command ``written`` knows, once."""
    execute, died = redis.execute_command, False

    async def _execute(*args: Any, **options: Any) -> Any:
        nonlocal died
        reply = await execute(*args, **options)
        if not died and written(args):
            died = True
            raise WorkerDiedError
        return reply

    monkeypatch.setattr(redis, "execute_command", _execute)
