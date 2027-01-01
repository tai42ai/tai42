"""The mark of an attempt that waited for a person: the attempts around the wait hold it, no other."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import Context

import pytest

from tai42_contract.tools import carried_person_wait, current_person_wait, note_person_waited, person_wait_scope


def test_a_wait_marks_every_attempt_around_it_and_no_later_one() -> None:
    async def attempts() -> list[bool]:
        with person_wait_scope() as outer:
            with person_wait_scope() as earlier:
                pass
            with person_wait_scope() as inner:
                assert not inner.waited
                await note_person_waited()
            with person_wait_scope() as later:
                pass
        return [mark.waited for mark in (outer, earlier, inner, later)]

    assert asyncio.run(attempts()) == [True, False, True, False]


def test_a_wait_outside_any_attempt_marks_none() -> None:
    async def attempts() -> bool:
        await note_person_waited()
        with person_wait_scope() as attempt:
            return attempt.waited

    assert not asyncio.run(attempts())


def _saying(said: list[str], what: str) -> Callable[[], Awaitable[None]]:
    async def says() -> None:
        await asyncio.sleep(0)
        said.append(what)

    return says


def test_a_mark_says_once_as_it_is_set_and_before_the_wait_that_its_attempt_waited() -> None:
    said: list[str] = []

    async def attempts() -> None:
        with person_wait_scope(on_waited=_saying(said, "outer")), person_wait_scope() as inner:
            assert said == []
            await note_person_waited()
            assert (inner.waited, said) == (True, ["outer"])
            await note_person_waited()
            with person_wait_scope(on_waited=_saying(said, "later")):
                await note_person_waited()

    asyncio.run(attempts())
    assert said == ["outer", "later"]


def test_a_wait_in_a_task_the_attempt_started_marks_the_attempt_which_says_so() -> None:
    said: list[str] = []

    async def attempts() -> bool:
        with person_wait_scope(on_waited=_saying(said, "attempt")) as attempt:
            await asyncio.create_task(note_person_waited())
        return attempt.waited

    assert asyncio.run(attempts())
    assert said == ["attempt"]


def test_a_mark_that_cannot_say_so_fails_the_attempt_as_it_would_wait_and_stands() -> None:
    async def unwritten() -> None:
        raise ConnectionError("the store gave no reply")

    async def attempts() -> bool:
        with (
            person_wait_scope(on_waited=unwritten) as attempt,
            pytest.raises(ConnectionError, match="the store gave no reply"),
        ):
            await note_person_waited()
        return attempt.waited

    assert asyncio.run(attempts())


async def _waits_in_a_context_of_its_own(carry: bool) -> None:
    """Wait for a person in a fresh context, under the mark in force here where ``carry``."""
    mark = current_person_wait() if carry else None

    async def root() -> None:
        with carried_person_wait(mark), person_wait_scope():
            await note_person_waited()
        assert current_person_wait() is None

    await asyncio.create_task(root(), context=Context())


def test_a_wait_in_a_context_of_its_own_marks_the_attempt_whose_mark_it_was_handed() -> None:
    async def attempts() -> tuple[bool, bool]:
        with person_wait_scope() as handing:
            await _waits_in_a_context_of_its_own(carry=True)
        with person_wait_scope() as keeping:
            await _waits_in_a_context_of_its_own(carry=False)
        return handing.waited, keeping.waited

    assert asyncio.run(attempts()) == (True, False)
