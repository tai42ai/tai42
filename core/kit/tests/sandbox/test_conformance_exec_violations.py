"""The exec checks have teeth: each FAILS loudly against a provider that breaks exactly the
exec property it certifies.

These drive the checks of :mod:`tai42_kit.sandbox.conformance_exec` against deliberately
non-conformant fakes: one that swallows a write after exit, one whose kill after exit is not
idempotent, one that cuts a one-shot exec's stdin short or raises for its unread stdin, one whose
kill drops the output it received before the kill, one whose command fails, and ones whose exec
misses a name of the session's env or its home, or whose overlay loses to them, drops them or stays
for the next exec. A held exec that fails to start is reported as
itself, never as the stop of the descendant it never started. The credential-channels item fails
where a secret is in the provider's object description or on a command line, and where a reader
reads nothing.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Sequence
from typing import ClassVar

import pytest
from tai42_contract.sandbox import (
    ExecResult,
    SandboxError,
)

from tai42_kit.sandbox import conformance_exec
from tai42_kit.sandbox.conformance_exec import (
    check_credential_channels_are_invisible,
    check_exec_and_env,
    check_interactive_exec,
    check_kill_keeps_received_output,
    check_one_shot_large_stdin,
    check_one_shot_unread_stdin,
)
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.ledger import SessionRow

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    CommandFailingSandbox,
    FakeExecHandle,
    FakeSandbox,
    FakeSandboxSession,
    exported_environment,
    fake_config,
    permissive_sandbox_of,
)


class _LenientHandle(FakeExecHandle):
    async def write_stdin(self, data: bytes) -> None:
        self._buffer.extend(data)  # never raises, even after exit


class _LenientSession(FakeSandboxSession):
    handle_cls: ClassVar[type[FakeExecHandle]] = _LenientHandle


class _LenientSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _LenientSession


class _KillOnceHandle(FakeExecHandle):
    """Raises on a kill after the exec has exited and was killed once: a kill that is not idempotent."""

    _killed = False

    async def kill(self) -> None:
        if self._killed:
            raise SandboxError("the exec was already killed")
        self._killed = True
        await super().kill()


class _KillOnceSession(FakeSandboxSession):
    handle_cls: ClassVar[type[FakeExecHandle]] = _KillOnceHandle


class _KillOnceSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _KillOnceSession


class _KillDropsOutputHandle(FakeExecHandle):
    """Drops the output it received and nothing read yet at a kill: the read after the kill misses it."""

    async def kill(self) -> None:
        self._buffer.clear()
        await super().kill()


class _KillDropsOutputSession(FakeSandboxSession):
    handle_cls: ClassVar[type[FakeExecHandle]] = _KillDropsOutputHandle


class _KillDropsOutputSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _KillDropsOutputSession


class _ShortStdinSession(FakeSandboxSession):
    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
        stdin: bytes,
        timeout_seconds: float,
    ) -> ExecResult:
        # Only the part of the stdin a pipe holds reaches the command.
        return await super()._run(argv, cwd=cwd, env=env, stdin=stdin[:65536], timeout_seconds=timeout_seconds)


class _ShortStdinSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _ShortStdinSession


class _UnreadStdinRaisesSession(FakeSandboxSession):
    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
        stdin: bytes,
        timeout_seconds: float,
    ) -> ExecResult:
        # A provider that takes the command's unread stdin as a failed write.
        if stdin and argv[0] == "head":
            raise SandboxError("sandbox exec stdin write failed: the exec's stdin pipe is closed")
        return await super()._run(argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds)


class _UnreadStdinRaisesSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _UnreadStdinRaisesSession


async def test_a_swallowed_write_after_exit_is_caught() -> None:
    with pytest.raises(AssertionError, match="write_stdin after exit"):
        await check_interactive_exec(with_permissive_policy(_LenientSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_kill_after_exit_that_is_not_idempotent_is_caught() -> None:
    with pytest.raises(AssertionError, match="kill after exit raised"):
        await check_interactive_exec(with_permissive_policy(_KillOnceSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_one_shot_stdin_that_does_not_come_back_whole_is_caught() -> None:
    with pytest.raises(AssertionError, match="did not come back whole"):
        await check_one_shot_large_stdin(with_permissive_policy(_ShortStdinSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_one_shot_exec_that_raises_for_its_command_s_unread_stdin_is_caught() -> None:
    with pytest.raises(SandboxError, match="stdin pipe is closed"):
        await check_one_shot_unread_stdin(with_permissive_policy(_UnreadStdinRaisesSandbox()), FAKE_CONFORMANCE_CONFIG)


async def test_a_kill_that_drops_the_output_received_before_it_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conformance_exec, "_BEFORE_KILL_SETTLE_SECONDS", 0.01)
    with pytest.raises(AssertionError, match=r"read after its kill gave stdout b'', not the b'conf-before-kill'"):
        await check_kill_keeps_received_output(
            with_permissive_policy(_KillDropsOutputSandbox()), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_kill_that_keeps_the_output_received_before_it_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conformance_exec, "_BEFORE_KILL_SETTLE_SECONDS", 0.01)
    await check_kill_keeps_received_output(with_permissive_policy(FakeSandbox()), FAKE_CONFORMANCE_CONFIG)


class _HeldStartFailsSession(FakeSandboxSession):
    def _interactive(self, argv: Sequence[str], *, timeout_seconds: float) -> FakeExecHandle:
        # The held exec never starts, so it writes no pidfile for the stop to read.
        if tuple(argv) == conformance_exec._BEFORE_KILL_HELD_ARGV:
            raise SandboxError("sandbox exec start failed: the runtime refused the exec")
        return super()._interactive(argv, timeout_seconds=timeout_seconds)

    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
        stdin: bytes,
        timeout_seconds: float,
    ) -> ExecResult:
        if tuple(argv) == conformance_exec._STOP_KILL_HOLDER_ARGV:
            return ExecResult(exit_code=1, stdout="", stderr="cat: no such file")
        return await super()._run(argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds)


class _HeldStartFailsSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _HeldStartFailsSession


async def test_a_held_exec_that_fails_to_start_is_reported_as_its_own_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conformance_exec, "_BEFORE_KILL_SETTLE_SECONDS", 0.01)
    with pytest.raises(SandboxError, match="the runtime refused the exec"):
        await check_kill_keeps_received_output(
            with_permissive_policy(_HeldStartFailsSandbox()), FAKE_CONFORMANCE_CONFIG
        )


class _DescribedEnvSandbox(FakeSandbox):
    """Writes the session's env into its object, as a provider whose object description shows its env."""

    async def describe(self, row: SessionRow) -> str:
        described = await super().describe(row)
        [held] = self.objects_of(row.workspace_key)
        private_files = self.sessions[str(held.provider_ref["id"])].private_files
        return "\n".join([described, *(content.decode() for content in private_files.values())])


class _EnvOnCommandLineSession(FakeSandboxSession):
    """Runs an interactive exec's command with its env overlay on the command line, ``env K=V argv``."""

    def _run_interactive(self, handle: FakeExecHandle, argv: Sequence[str], block: bytes) -> None:
        self.command_lines.append(" ".join(["env", *block.decode().split("\n"), *argv]))
        super()._run_interactive(handle, argv, block)


class _EnvOnCommandLineSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _EnvOnCommandLineSession


async def _describes_nothing(_row: SessionRow) -> str:
    return ""


async def test_a_secret_in_the_object_description_is_caught() -> None:
    sandbox = with_permissive_policy(_DescribedEnvSandbox())
    with pytest.raises(AssertionError, match=r"\['spec'\] channel\(s\) is readable from the object description"):
        await check_credential_channels_are_invisible(sandbox, fake_config(sandbox))


async def test_a_secret_on_a_command_line_is_caught() -> None:
    sandbox = with_permissive_policy(_EnvOnCommandLineSandbox())
    with pytest.raises(AssertionError, match=r"\['exec'\] channel\(s\) is readable from the process list"):
        await check_credential_channels_are_invisible(sandbox, fake_config(sandbox))


async def test_a_reader_that_describes_nothing_is_caught() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    config = dataclasses.replace(fake_config(sandbox), describe=_describes_nothing)
    with pytest.raises(AssertionError, match="the object description read nothing, so it proves nothing"):
        await check_credential_channels_are_invisible(sandbox, config)


async def test_the_fake_passes_the_credential_channels_item() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await check_credential_channels_are_invisible(sandbox, fake_config(sandbox))


class _MisEnvironedSession(FakeSandboxSession):
    """A session one of whose two execs, the ``interactive`` one or the one-shot, runs in another environment."""

    interactive: ClassVar[bool]

    def _exec_environment(self, block: bytes, *, interactive: bool) -> dict[str, str]:
        if interactive is not self.interactive:
            return super()._exec_environment(block, interactive=interactive)
        return self._misread(block)

    def _misread(self, block: bytes) -> dict[str, str]:
        raise NotImplementedError

    def _read(self, block: bytes) -> dict[str, str]:
        return super()._exec_environment(block, interactive=self.interactive)


class _EnvEmptyingSession(_MisEnvironedSession):
    def _misread(self, block: bytes) -> dict[str, str]:
        return self._read(block) | {"CONF_SECRET": ""}


class _ImageHomeSession(_MisEnvironedSession):
    def _misread(self, block: bytes) -> dict[str, str]:
        return self._read(block) | {"HOME": "/root"}


class _OverlayUnderTheBaseSession(_MisEnvironedSession):
    def _misread(self, block: bytes) -> dict[str, str]:
        return self._read(block) | self._read(b"")


class _OverlayReplacingTheBaseSession(_MisEnvironedSession):
    def _misread(self, block: bytes) -> dict[str, str]:
        return exported_environment(block) | {"CONF_KEPT": ""} if block else self._read(block)


class _OverlayKeptSession(_MisEnvironedSession):
    """An exec's overlay stays for the execs after it."""

    _kept = b""

    def _misread(self, block: bytes) -> dict[str, str]:
        self._kept = block or self._kept
        return self._read(self._kept)


async def test_an_exec_whose_command_fails_is_caught() -> None:
    with pytest.raises(AssertionError, match="printenv CONF_SECRET exited 1"):
        await check_exec_and_env(with_permissive_policy(CommandFailingSandbox("printenv")), FAKE_CONFORMANCE_CONFIG)


async def test_an_interactive_exec_whose_command_fails_is_caught() -> None:
    class _NoEnvironmentSession(_MisEnvironedSession):
        interactive: ClassVar[bool] = True

        def _misread(self, block: bytes) -> dict[str, str]:
            return {}

    with pytest.raises(AssertionError, match=r"the interactive printenv CONF_SECRET exited \[1\]"):
        await check_exec_and_env(permissive_sandbox_of(_NoEnvironmentSession), FAKE_CONFORMANCE_CONFIG)


@pytest.mark.parametrize(("interactive", "door"), [(False, "one-shot"), (True, "interactive")])
@pytest.mark.parametrize(
    ("session_cls", "clause"),
    [
        (_EnvEmptyingSession, "spec.env and the home were not the base env of"),
        (_ImageHomeSession, "spec.env and the home were not the base env of"),
        (_OverlayUnderTheBaseSession, "an exec's own env did not win over the base env of"),
        (_OverlayReplacingTheBaseSession, "an exec's own env did not win over the base env of"),
        (_OverlayKeptSession, "an earlier exec's own env reached"),
    ],
)
async def test_an_exec_in_another_environment_than_its_own_over_the_session_s_is_caught(
    session_cls: type[_MisEnvironedSession],
    clause: str,
    interactive: bool,
    door: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_cls, "interactive", interactive, raising=False)
    with pytest.raises(AssertionError, match=rf"^{re.escape(clause)} the {door} exec: "):
        await check_exec_and_env(permissive_sandbox_of(session_cls), FAKE_CONFORMANCE_CONFIG)


async def test_a_large_one_shot_stdin_whose_command_fails_is_caught() -> None:
    with pytest.raises(AssertionError, match="cat of a large one-shot stdin exited 1"):
        await check_one_shot_large_stdin(with_permissive_policy(CommandFailingSandbox("cat")), FAKE_CONFORMANCE_CONFIG)


async def test_an_unread_one_shot_stdin_whose_command_fails_is_caught() -> None:
    with pytest.raises(AssertionError, match="head -c 1 of a large one-shot stdin gave exit 1"):
        await check_one_shot_unread_stdin(
            with_permissive_policy(CommandFailingSandbox("head")), FAKE_CONFORMANCE_CONFIG
        )


async def test_a_process_listing_that_fails_is_caught() -> None:
    sandbox = with_permissive_policy(CommandFailingSandbox("sh"))
    with pytest.raises(AssertionError, match="the process listing exited 1: sh: failed"):
        await check_credential_channels_are_invisible(sandbox, fake_config(sandbox))
