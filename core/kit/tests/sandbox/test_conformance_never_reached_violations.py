"""The deadline checks fail a provider whose execs never reach the point of their command a case judges.

Each run of such a case is unjudged, so the check fails at its last deadline as never judged,
never passing. These drive the group-stop deadline checks, the recorded-writer timeout-count
checks and the output-holder checks against a provider whose execs run to their deadline with
their command getting nowhere: no file left, no output given.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import ExecResult, SandboxExecTimeoutError

from tai42_kit.sandbox import ManagedSandbox, SandboxConformanceConfig, conformance_deadline, conformance_output_holder
from tai42_kit.sandbox.conformance_deadline import (
    check_exec_timeout_counts_output,
    check_interactive_timeout_counts_large_output,
)
from tai42_kit.sandbox.conformance_group_stop import (
    check_interactive_deadline_kills_what_the_command_left_in_its_group,
    check_one_shot_deadline_kills_what_the_command_left_in_its_group,
)
from tai42_kit.sandbox.conformance_output_holder import (
    check_output_holder_at_deadline_times_out,
    check_signalled_exec_with_output_holder_times_out,
)
from tai42_kit.time_testing import in_virtual_time

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    FakeExecHandle,
    FakeSandboxSession,
    group_stop_case_of,
    permissive_sandbox_of,
)

# The execs of the deadline cases that judge a point their command reaches, but the group-stop ones.
_JUDGED_EXECS = (
    conformance_deadline._RECORDED_WRITER_ARGV,
    conformance_deadline._LARGE_RECORDED_WRITER_ARGV,
    conformance_output_holder._OUTPUT_HELD_AFTER_EXIT_ARGV,
    conformance_output_holder._OUTPUT_HELD_WHILE_RUNNING_ARGV,
)


def _is_judged_exec(argv: Sequence[str]) -> bool:
    return group_stop_case_of(argv) is not None or tuple(argv) in _JUDGED_EXECS


class _NeverReachesSession(FakeSandboxSession):
    """Runs every deadline case's exec to its deadline, its command getting nowhere: no file left, no output given."""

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
        if _is_judged_exec(argv):
            await asyncio.sleep(timeout_seconds)
            raise SandboxExecTimeoutError(timeout_seconds=timeout_seconds, stdout_len=0, stderr_len=0)
        return await super().exec(
            argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
        )

    def _interactive(self, argv: Sequence[str], *, timeout_seconds: float) -> FakeExecHandle:
        if _is_judged_exec(argv):
            return self.handle_cls(argv, timeout_seconds=timeout_seconds)
        return super()._interactive(argv, timeout_seconds=timeout_seconds)


@in_virtual_time
@pytest.mark.parametrize(
    "check",
    [
        check_one_shot_deadline_kills_what_the_command_left_in_its_group,
        check_interactive_deadline_kills_what_the_command_left_in_its_group,
        check_exec_timeout_counts_output,
        check_interactive_timeout_counts_large_output,
        check_output_holder_at_deadline_times_out,
        check_signalled_exec_with_output_holder_times_out,
    ],
)
async def test_an_exec_that_never_reaches_the_point_its_case_judges_fails_as_never_judged(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]],
) -> None:
    with pytest.raises(AssertionError, match="was never judged"):
        await check(permissive_sandbox_of(_NeverReachesSession), FAKE_CONFORMANCE_CONFIG)
