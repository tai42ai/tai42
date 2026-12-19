"""Each act is tried whatever the others' outcome; the first failure raises as it is, the rest noted on it."""

from __future__ import annotations

import asyncio

import pytest

from tai42_kit.utils.attempt_each import attempt_each


class _FirstError(Exception):
    pass


async def test_every_act_runs_in_order_when_none_fails() -> None:
    ran: list[str] = []

    async def act(name: str) -> None:
        ran.append(name)

    await attempt_each((lambda: act("a"), lambda: act("b"), lambda: act("c")))

    assert ran == ["a", "b", "c"]


async def test_the_acts_after_a_failure_still_run_and_the_first_failure_raises_as_it_is() -> None:
    ran: list[str] = []

    async def fail_first() -> None:
        ran.append("first")
        raise _FirstError("first down")

    async def fail_second() -> None:
        ran.append("second")
        raise ValueError("second down")

    async def succeed() -> None:
        ran.append("third")

    with pytest.raises(_FirstError, match="first down") as raised:
        await attempt_each((fail_first, fail_second, succeed))

    assert ran == ["first", "second", "third"]
    assert raised.value.__notes__ == [f"also failed: {ValueError('second down')!r}"]


async def test_a_single_failure_carries_no_note() -> None:
    async def fail() -> None:
        raise _FirstError("down")

    async def succeed() -> None:
        return None

    with pytest.raises(_FirstError) as raised:
        await attempt_each((succeed, fail))

    assert not hasattr(raised.value, "__notes__")


async def test_one_failure_two_acts_raise_is_noted_once() -> None:
    shared = _FirstError("shared down")
    other = ValueError("other down")

    async def fail_shared() -> None:
        raise shared

    async def fail_other() -> None:
        raise other

    with pytest.raises(_FirstError) as raised:
        await attempt_each((fail_shared, fail_other, fail_shared, fail_other))

    assert raised.value is shared
    assert raised.value.__notes__ == [f"also failed: {other!r}"]


async def test_a_cancellation_ends_the_run_at_once() -> None:
    ran: list[str] = []

    async def cancelled() -> None:
        ran.append("cancelled")
        raise asyncio.CancelledError

    async def after() -> None:
        ran.append("after")

    with pytest.raises(asyncio.CancelledError):
        await attempt_each((cancelled, after))

    assert ran == ["cancelled"]
