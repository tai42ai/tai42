"""An owed completion held for the door its act serves: raised at the door's exit, or at once where no door is open."""

from __future__ import annotations

import pytest

from tai42_skeleton.ownership.owed_completion import (
    PrincipalEndNotCompleteError,
    PrincipalEndNotToldError,
    hold_owed_completion_for_the_door,
    owed_completion_answered_at_the_door,
)


def _owed() -> PrincipalEndNotToldError:
    return PrincipalEndNotToldError("usr-2", "disabled", "administrator A", RuntimeError("feed down"))


def test_an_owed_completion_with_no_door_open_is_raised_at_once() -> None:
    owed = _owed()
    with pytest.raises(PrincipalEndNotToldError) as raised:
        hold_owed_completion_for_the_door(owed)
    assert raised.value is owed


async def test_an_owed_tell_held_inside_the_door_is_raised_at_its_exit_after_the_body_completes() -> None:
    owed = _owed()
    finished: list[str] = []

    async def door() -> None:
        async with owed_completion_answered_at_the_door():
            hold_owed_completion_for_the_door(owed)
            finished.append("the rest of the body")

    with pytest.raises(PrincipalEndNotToldError) as raised:
        await door()
    assert raised.value is owed
    assert finished == ["the rest of the body"]
    with pytest.raises(PrincipalEndNotToldError):
        hold_owed_completion_for_the_door(_owed())


async def test_a_body_that_raises_after_a_held_completion_propagates_its_own_error() -> None:
    async def door() -> None:
        async with owed_completion_answered_at_the_door():
            hold_owed_completion_for_the_door(_owed())
            raise LookupError("the body's own")

    with pytest.raises(LookupError, match=r"^the body's own$"):
        await door()
    with pytest.raises(PrincipalEndNotToldError):
        hold_owed_completion_for_the_door(_owed())


async def test_a_door_whose_body_holds_nothing_exits_quietly() -> None:
    async with owed_completion_answered_at_the_door():
        pass


async def test_an_end_s_failed_step_held_inside_the_door_is_raised_at_its_exit_with_its_text() -> None:
    owed = PrincipalEndNotCompleteError("usr-2", "disabled", TimeoutError("vendor revocation timed out"))
    finished: list[str] = []

    async def door() -> None:
        async with owed_completion_answered_at_the_door():
            hold_owed_completion_for_the_door(owed)
            finished.append("the rest of the body")

    with pytest.raises(PrincipalEndNotCompleteError) as raised:
        await door()
    assert raised.value is owed
    assert raised.value.status == 503
    assert str(raised.value) == "principal usr-2 was disabled; its end is not yet complete: vendor revocation timed out"
    assert finished == ["the rest of the body"]
