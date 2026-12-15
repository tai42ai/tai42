"""The group-stop checks have teeth: each FAILS loudly against a provider whose stop spares what a command left.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_group_stop` against deliberately
non-conformant fakes: an exec ended at its command's exit while a process it left in its group
holds its output, a stop that notes that process as a holder of the output, a stop that leaves
it running, on a host that starts it at once or late, and a ``kill()`` whose output never ends
or ends without its exit item.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult, SandboxExecTimeoutError, SandboxStreamChunk, SandboxStreamExit

from tai42_kit.sandbox import ManagedSandbox, SandboxConformanceConfig, conformance_group_stop
from tai42_kit.sandbox.conformance_group_stop import (
    check_interactive_deadline_kills_what_the_command_left_in_its_group,
    check_kill_kills_what_the_command_left_in_its_group,
    check_one_shot_deadline_kills_what_the_command_left_in_its_group,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.exec_kill import OUTPUT_HELD_NOTE
from tai42_kit.time_testing import in_virtual_time, park_until

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    FakeExecHandle,
    FakeSandbox,
    FakeSandboxSession,
    group_stop_case_of,
    permissive_sandbox_of,
)


@pytest.fixture(autouse=True)
def _short_left_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every bound of a case, its left process's sleep among them, is a fraction of a second, so the checks run fast."""
    monkeypatch.setattr(conformance_group_stop, "_LEFT_IN_GROUP_MARGIN_SECONDS", 0.1)
    monkeypatch.setattr(conformance_group_stop, "_LEFT_IN_GROUP_EXITED_SECONDS", 0.0)
    monkeypatch.setattr(conformance_group_stop, "_LEFT_IN_GROUP_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(conformance_group_stop, "_LEFT_IN_GROUP_END_SECONDS", 0.2)


# How long after its exec starts a slow host starts a group-stop case's left process: within the
# fourth run's deadline, past the third's by more than the margin, so a look bounded at least that
# far past a run's deadline judges the third run before its left process leaves its late marker.
_LATE_START_SECONDS = 0.65


def _late_marker(session: FakeSandboxSession, case: str) -> str:
    return session._resolve(conformance_group_stop._markers(case)[1])


class _OneShotSession(FakeSandboxSession):
    """Runs the one-shot group-stop case's exec as :meth:`left_in_group` says, every other exec as the fake does."""

    async def left_in_group(self, timeout_seconds: float) -> ExecResult:
        raise NotImplementedError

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
        if (group_stop_case := group_stop_case_of(argv)) is not None and group_stop_case[0] == "one-shot":
            self._files[self._resolve(conformance_group_stop._markers("one-shot")[0])] = b""
            return await self.left_in_group(timeout_seconds)
        return await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
        )


class _EndsAtCommandExitSession(_OneShotSession):
    async def left_in_group(self, timeout_seconds: float) -> ExecResult:
        return ExecResult(exit_code=0, stdout="conf-left-ready\n", stderr="")


class _NotesHolderSession(_OneShotSession):
    async def left_in_group(self, timeout_seconds: float) -> ExecResult:
        timeout = SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
        timeout.add_note(OUTPUT_HELD_NOTE)
        raise timeout


class _SparesLeftProcessSession(_OneShotSession):
    async def left_in_group(self, timeout_seconds: float) -> ExecResult:
        # The deadline's stop kills the command alone: the process it left runs on to its late marker.
        self._files[_late_marker(self, "one-shot")] = b""
        raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)


class _NeverEndsOneShotSession(_OneShotSession):
    async def left_in_group(self, timeout_seconds: float) -> ExecResult:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")  # pragma: no cover - the wait above never returns


class _SparesLeftProcessHandle(FakeExecHandle):
    """A stop that ends the exec but spares the process its command left: its late effect still runs."""

    def _end(self) -> None:
        # The deadline timer alone is the exec's; every other timer is the left process's own.
        self._timers = self._timers[:1]
        super()._end()


class _NotesHolderHandle(FakeExecHandle):
    """Notes a holder of the output on every timeout."""

    async def _stream(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        yield SandboxStreamChunk(stream="stdout", data=bytes(self._buffer))
        await park_until(self._ended)
        timeout = SandboxExecTimeoutError(
            timeout_seconds=self._timeout_seconds, stdout_len=len(self._buffer), stderr_len=0
        )
        timeout.add_note(OUTPUT_HELD_NOTE)
        raise timeout


class _EndsAtCommandExitHandle(FakeExecHandle):
    """Ends the output with its exit item once the command's line is out, as at the command's exit."""

    async def _stream(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        yield SandboxStreamChunk(stream="stdout", data=bytes(self._buffer))
        yield SandboxStreamExit(exit_code=0)


class _KillNeverEndsHandle(FakeExecHandle):
    """A ``kill()`` that leaves the output open, as while the process the command left still holds it."""

    async def kill(self) -> None:
        return None

    async def _stream(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        yield SandboxStreamChunk(stream="stdout", data=bytes(self._buffer))
        await asyncio.Event().wait()


class _KillEndsWithoutExitHandle(FakeExecHandle):
    """Ends a killed exec's output with no exit item."""

    async def _stream(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        yield SandboxStreamChunk(stream="stdout", data=bytes(self._buffer))
        await park_until(self._ended)


class _StartsLeftProcessLateSession(FakeSandboxSession):
    """A host that starts a group-stop case's left process :data:`_LATE_START_SECONDS` late; every stop spares it.

    A case's exec ends the markers still to come of the process its earlier exec left, so each run
    of the case finds only its own exec's markers.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._markers_to_come: dict[str, tuple[asyncio.TimerHandle, ...]] = {}

    def _start_left_process_late(self, argv: Sequence[str]) -> bool:
        """Start ``argv``'s left process late, where ``argv`` is a group-stop case's exec; whether it is."""
        if (group_stop_case := group_stop_case_of(argv)) is None:
            return False
        case, sleep_seconds = group_stop_case
        for marker_to_come in self._markers_to_come.get(case, ()):
            marker_to_come.cancel()
        started, late = (self._resolve(marker) for marker in conformance_group_stop._markers(case))
        loop = asyncio.get_running_loop()
        self._markers_to_come[case] = (
            loop.call_later(_LATE_START_SECONDS, self._files.__setitem__, started, b""),
            loop.call_later(_LATE_START_SECONDS + sleep_seconds, self._files.__setitem__, late, b""),
        )
        return True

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
        if self._start_left_process_late(argv):
            await asyncio.sleep(timeout_seconds)
            raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
        return await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
        )

    def _interactive(self, argv: Sequence[str], *, timeout_seconds: float) -> FakeExecHandle:
        if self._start_left_process_late(argv):
            return self.handle_cls(argv, timeout_seconds=timeout_seconds)
        return super()._interactive(argv, timeout_seconds=timeout_seconds)


def _session_running(handle_cls: type[FakeExecHandle]) -> type[FakeSandboxSession]:
    """The fake session class whose execs run as ``handle_cls``."""
    return type(f"{handle_cls.__name__}Session", (FakeSandboxSession,), {"handle_cls": handle_cls})


async def test_the_fake_passes_the_group_stop_checks() -> None:
    for check in (
        check_one_shot_deadline_kills_what_the_command_left_in_its_group,
        check_interactive_deadline_kills_what_the_command_left_in_its_group,
        check_kill_kills_what_the_command_left_in_its_group,
    ):
        await check(with_permissive_policy(FakeSandbox()), FAKE_CONFORMANCE_CONFIG)


@pytest.mark.parametrize(
    ("session_cls", "match"),
    [
        (_EndsAtCommandExitSession, "holding its output returned exit 0 instead of raising its timeout"),
        (_NotesHolderSession, "noting that a process still held its output"),
        (_SparesLeftProcessSession, "was not killed by a one-shot exec's deadline"),
        (_NeverEndsOneShotSession, "did not raise its timeout within"),
    ],
    ids=["ends-at-command-exit", "notes-holder", "spares-left-process", "never-ends"],
)
async def test_a_one_shot_deadline_that_spares_what_the_command_left_is_caught(
    session_cls: type[FakeSandboxSession], match: str
) -> None:
    with pytest.raises(AssertionError, match=match):
        await check_one_shot_deadline_kills_what_the_command_left_in_its_group(
            permissive_sandbox_of(session_cls), FAKE_CONFORMANCE_CONFIG
        )


@pytest.mark.parametrize(
    ("handle_cls", "match"),
    [
        (_EndsAtCommandExitHandle, "holding its output ended with"),
        (_NotesHolderHandle, "noting that a process still held its output"),
        (_SparesLeftProcessHandle, "was not killed by an interactive exec's deadline"),
        (_KillNeverEndsHandle, "did not raise its timeout within"),
    ],
    ids=["ends-at-command-exit", "notes-holder", "spares-left-process", "never-ends"],
)
async def test_an_interactive_deadline_that_spares_what_the_command_left_is_caught(
    handle_cls: type[FakeExecHandle], match: str
) -> None:
    with pytest.raises(AssertionError, match=match):
        await check_interactive_deadline_kills_what_the_command_left_in_its_group(
            permissive_sandbox_of(_session_running(handle_cls)), FAKE_CONFORMANCE_CONFIG
        )


@in_virtual_time
@pytest.mark.parametrize(
    "check",
    [
        check_one_shot_deadline_kills_what_the_command_left_in_its_group,
        check_interactive_deadline_kills_what_the_command_left_in_its_group,
    ],
)
async def test_a_deadline_that_spares_what_the_command_left_on_a_host_that_starts_it_late_is_caught(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]],
) -> None:
    with pytest.raises(AssertionError, match="was not killed by"):
        await check(permissive_sandbox_of(_StartsLeftProcessLateSession), FAKE_CONFORMANCE_CONFIG)


@pytest.mark.parametrize(
    ("handle_cls", "match"),
    [
        (_KillNeverEndsHandle, "did not end its output within"),
        (_KillEndsWithoutExitHandle, "with one exit item"),
        (_SparesLeftProcessHandle, r"was not killed by kill\(\)"),
    ],
    ids=["never-ends", "no-exit-item", "spares-left-process"],
)
async def test_a_kill_that_spares_what_the_command_left_is_caught(handle_cls: type[FakeExecHandle], match: str) -> None:
    with pytest.raises(AssertionError, match=match):
        await check_kill_kills_what_the_command_left_in_its_group(
            permissive_sandbox_of(_session_running(handle_cls)), FAKE_CONFORMANCE_CONFIG
        )
