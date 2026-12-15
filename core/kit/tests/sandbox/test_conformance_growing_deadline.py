"""A growing-deadline case is judged once: run once when judged, failed at once under its own words when failing,
run again at twice its deadline while unjudged up to its last; and each run starts with its leftovers removed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult

from tai42_kit.sandbox.conformance_growing_deadline import (
    DeadlineCaseUnjudgedError,
    judge_at_growing_deadlines,
    remove_leftovers_and_read_clock,
)
from tai42_kit.sandbox.conformance_harness import conformance_spec, has_file
from tai42_kit.time_testing import in_virtual_time

from .fakes import FAKE_CONFORMANCE_CONFIG, FakeSandboxSession, permissive_sandbox_of

# The deadline a stand-in case first runs at.
_FIRST_DEADLINE_SECONDS = 1.0

# The file an earlier run of a case left, and how long the removal of a case's leftovers takes.
_LEFTOVER = "conf-leftover"
_REMOVAL_SECONDS = 2.0


def _stand_in_case(*outcomes: Exception | None) -> tuple[Callable[[float], Awaitable[None]], list[float]]:
    """A case meeting each run with the next of ``outcomes`` (``None``: judged, passing), and its deadlines so far."""
    deadlines: list[float] = []

    async def case(deadline_seconds: float) -> None:
        deadlines.append(deadline_seconds)
        outcome = outcomes[len(deadlines) - 1]
        if outcome is not None:
            raise outcome

    return case, deadlines


async def test_a_judged_case_runs_once() -> None:
    case, deadlines = _stand_in_case(None)
    await judge_at_growing_deadlines(case, _FIRST_DEADLINE_SECONDS, "the stand-in case")
    assert deadlines == [_FIRST_DEADLINE_SECONDS]


async def test_a_failing_case_fails_at_its_first_run_under_its_own_words() -> None:
    failure = AssertionError("the stand-in case's own failure")
    case, deadlines = _stand_in_case(*[failure] * 5)
    with pytest.raises(AssertionError) as raised:
        await judge_at_growing_deadlines(case, _FIRST_DEADLINE_SECONDS, "the stand-in case")
    assert raised.value is failure
    assert deadlines == [_FIRST_DEADLINE_SECONDS]


async def test_an_unjudged_case_runs_again_at_twice_its_deadline_until_judged() -> None:
    case, deadlines = _stand_in_case(DeadlineCaseUnjudgedError("not there yet"), None)
    await judge_at_growing_deadlines(case, _FIRST_DEADLINE_SECONDS, "the stand-in case")
    assert deadlines == [_FIRST_DEADLINE_SECONDS, 2 * _FIRST_DEADLINE_SECONDS]


async def test_a_case_unjudged_at_its_last_deadline_fails_as_never_judged() -> None:
    case, deadlines = _stand_in_case(*[DeadlineCaseUnjudgedError("never there")] * 6)
    with pytest.raises(
        AssertionError, match=r"^the stand-in case was never judged: at a 16\.0s deadline too, never there$"
    ):
        await judge_at_growing_deadlines(case, _FIRST_DEADLINE_SECONDS, "the stand-in case")
    assert deadlines == [_FIRST_DEADLINE_SECONDS * 2**doubling for doubling in range(5)]


class _SlowRemovalSession(FakeSandboxSession):
    """Takes :data:`_REMOVAL_SECONDS` over each removal of files."""

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        if list(argv[:2]) == ["rm", "-f"]:
            await asyncio.sleep(_REMOVAL_SECONDS)
        return await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
        )


@in_virtual_time
async def test_a_case_run_removes_its_leftovers_before_it_reads_the_clock() -> None:
    session = await permissive_sandbox_of(_SlowRemovalSession).create_session(conformance_spec(FAKE_CONFORMANCE_CONFIG))
    try:
        await session.put_file(_LEFTOVER, b"")
        assert await has_file(session, _LEFTOVER)
        before = asyncio.get_running_loop().time()
        started = await remove_leftovers_and_read_clock(session, _LEFTOVER)
        assert not await has_file(session, _LEFTOVER)
        assert started >= before + _REMOVAL_SECONDS
    finally:
        await session.destroy()
