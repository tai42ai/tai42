"""The environment checks have teeth: each FAILS loudly against a sandbox that breaks exactly the
property it certifies.

The credential-channels item fails where a secret is in the provider's object description or on a
command line, where a reader reads nothing and where the process listing fails or passes the exec output bound. The
prepared-environment item fails against a fake whose prepare's hit keeps ``last_used_at``, whose
create naming the environment keeps it, that prepares a definition anew on each call, lists nothing,
keeps an environment past the retention, or reports a prepare whose primitive raised done or as
another failure, or whose stopped preparer's claim holds the next one, and passes a provider whose create outlasts the
retention or whose prepare takes minutes. The package items fail
where an environment's commands are not on ``PATH``, before a sleep or after the wake, and the removed-environment
item where a provider says an environment it no longer holds still stands. The private-directory item fails where the
session finds that directory to be its temp folder.
"""

from __future__ import annotations

import asyncio
import dataclasses
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
from tai42_contract.sandbox import (
    ExecResult,
    PreparedEnvironment,
    PreparedEnvironmentRef,
    ProviderCapabilities,
    SandboxError,
    SandboxIsolation,
    SandboxSessionSpec,
)

from tai42_kit.sandbox import ClaimRenewal, ProviderRef, ReadyEnvironment
from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_env import (
    _NOT_THE_TEMP_FOLDER_SCRIPT,
    _PROCESS_LIST_ARGV,
    _prepared_after,
    check_a_package_on_path,
    check_a_removed_environment_is_prepared_again,
    check_credential_channels_are_invisible,
    check_prepared_environment,
    check_the_environment_is_rebuilt_on_a_wake,
    check_the_private_directory_is_not_the_temp_folder,
)
from tai42_kit.sandbox.conformance_harness import (
    environment_template_of,
    no_claim_to_lose,
    overridden_settings,
    with_permissive_policy,
)
from tai42_kit.sandbox.environment_ledger import EnvironmentLedger, EnvironmentUse
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.prepared import PreparedEnvironments
from tai42_kit.time_testing import in_virtual_time

from .fakes import (
    FAKE_CONFORMANCE_CONFIG,
    CommandFailingSandbox,
    FakeExecHandle,
    FakeSandbox,
    FakeSandboxSession,
    fake_config,
)

_SHORT_RETENTION_SECONDS = 10


async def _keeping_last_used_at[T](ledger: EnvironmentLedger, cache_key: str, act: Callable[[], Awaitable[T]]) -> T:
    """Run ``act``, then write back the ``last_used_at`` the row of ``cache_key`` held before it."""
    row_key = ledger._row_key(cache_key)
    async with ledger._store.client() as redis:
        before = await cast("Any", redis.hget(row_key, "last_used_at"))
    done = await act()
    if before:
        async with ledger._store.client() as redis:
            await cast("Any", redis.hset(row_key, "last_used_at", before))
    return done


class _HitKeepingEnvironments(PreparedEnvironments):
    """A store whose prepare returns the cached ref with ``last_used_at`` unmoved."""

    async def prepare(
        self,
        sandbox: ManagedSandbox,
        environment: PreparedEnvironment,
        *,
        capabilities: ProviderCapabilities,
        isolation: SandboxIsolation,
    ) -> PreparedEnvironmentRef:
        return await _keeping_last_used_at(
            self._ledger,
            environment.cache_key,
            lambda: super(_HitKeepingEnvironments, self).prepare(
                sandbox, environment, capabilities=capabilities, isolation=isolation
            ),
        )


class _UseKeepingLedger(EnvironmentLedger):
    """A ledger whose use of an environment by a create leaves its ``last_used_at`` unmoved."""

    async def use(self, cache_key: str) -> EnvironmentUse:
        return await _keeping_last_used_at(self, cache_key, lambda: super(_UseKeepingLedger, self).use(cache_key))


def _with_environments(store: type[PreparedEnvironments]) -> FakeSandbox:
    sandbox = FakeSandbox()
    sandbox.prepared_environments = store(
        sandbox.environment_ledger, sandbox.session_ledger, now=lambda: sandbox._now()
    )
    return with_permissive_policy(sandbox)


async def test_a_prepare_s_hit_that_does_not_move_last_used_at_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepare's hit did not move"):
        await check_prepared_environment(_with_environments(_HitKeepingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_create_that_does_not_move_the_last_used_at_of_its_environment_is_caught() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    sandbox.environment_ledger = _UseKeepingLedger(sandbox._store, now=lambda: sandbox._now())
    with pytest.raises(AssertionError, match="a create naming a prepared environment did not move"):
        await check_prepared_environment(sandbox, FAKE_CONFORMANCE_CONFIG)


class _AnewEnvironments(PreparedEnvironments):
    """A store whose prepare runs the provider's prepare on each call."""

    async def prepare(
        self,
        sandbox: ManagedSandbox,
        environment: PreparedEnvironment,
        *,
        capabilities: ProviderCapabilities,
        isolation: SandboxIsolation,
    ) -> PreparedEnvironmentRef:
        await sandbox._prepare_environment(environment, environment.cache_key, no_claim_to_lose, isolation=isolation)
        return await super().prepare(sandbox, environment, capabilities=capabilities, isolation=isolation)


class _UnlistingEnvironments(PreparedEnvironments):
    """A store that lists no prepared environment."""

    async def list_ready(self) -> list[PreparedEnvironmentRef]:
        return []


class _RetainingEnvironments(PreparedEnvironments):
    """A store whose retention removes nothing."""

    async def remove_expired(self, sandbox: ManagedSandbox) -> list[str]:
        return []


class _UnreportingEnvironments(PreparedEnvironments):
    """A store whose retention removes what is past it and returns none of it."""

    async def remove_expired(self, sandbox: ManagedSandbox) -> list[str]:
        await super().remove_expired(sandbox)
        return []


class _FailureSwallowingEnvironments(PreparedEnvironments):
    """A store whose prepare reports done when its primitive raised."""

    async def prepare(
        self,
        sandbox: ManagedSandbox,
        environment: PreparedEnvironment,
        *,
        capabilities: ProviderCapabilities,
        isolation: SandboxIsolation,
    ) -> PreparedEnvironmentRef:
        try:
            return await super().prepare(sandbox, environment, capabilities=capabilities, isolation=isolation)
        except SandboxError:
            return PreparedEnvironmentRef(cache_key=environment.cache_key)


class _FailureReplacingEnvironments(PreparedEnvironments):
    """A store whose prepare raises a failure of its own in place of its primitive's."""

    async def prepare(
        self,
        sandbox: ManagedSandbox,
        environment: PreparedEnvironment,
        *,
        capabilities: ProviderCapabilities,
        isolation: SandboxIsolation,
    ) -> PreparedEnvironmentRef:
        try:
            return await super().prepare(sandbox, environment, capabilities=capabilities, isolation=isolation)
        except SandboxError as failed:
            raise SandboxError("the prepare failed") from failed


async def test_a_second_prepare_of_one_definition_that_prepares_it_again_is_caught() -> None:
    with pytest.raises(AssertionError, match="a second prepare of one definition prepared it again"):
        await check_prepared_environment(_with_environments(_AnewEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_prepared_environment_that_is_not_listed_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepared environment was not listed"):
        await check_prepared_environment(_with_environments(_UnlistingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_retention_that_keeps_an_environment_no_row_names_is_caught() -> None:
    with pytest.raises(AssertionError, match="the retention past its last use did not remove the prepared environment"):
        await check_prepared_environment(_with_environments(_RetainingEnvironments), FAKE_CONFORMANCE_CONFIG)


@in_virtual_time
async def test_a_retention_that_does_not_return_what_it_removed_is_caught() -> None:
    with pytest.raises(AssertionError, match="the retention did not return as removed an environment past it"):
        await check_prepared_environment(_with_environments(_UnreportingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_prepare_whose_primitive_raised_reported_done_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepare whose primitive raised reported done"):
        await check_prepared_environment(_with_environments(_FailureSwallowingEnvironments), FAKE_CONFORMANCE_CONFIG)


async def test_a_prepare_whose_primitive_raised_raising_another_failure_is_caught() -> None:
    with pytest.raises(AssertionError, match="a prepare that raised after its claim did not keep its class"):
        await check_prepared_environment(_with_environments(_FailureReplacingEnvironments), FAKE_CONFORMANCE_CONFIG)


class _KeptClaimLedger(EnvironmentLedger):
    """A ledger whose take of a free key leaves a claim that lapses only after an hour."""

    async def take_free(self, cache_key: str, claim: Claim) -> bool:
        return await super().take_free(cache_key, Claim.new(3600))


@in_virtual_time
async def test_a_stopped_preparer_s_claim_that_holds_the_next_one_is_caught() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    environment = environment_template_of(FAKE_CONFORMANCE_CONFIG).definition
    assert await _KeptClaimLedger(sandbox._store, now=sandbox._now).take_free(environment.cache_key, Claim.new(0.1))
    with pytest.raises(TimeoutError):
        await _prepared_after(sandbox, environment, "a lapsed claim")


class _SlowPrepareSandbox(FakeSandbox):
    """A provider whose prepare takes ten minutes."""

    async def _prepare_environment(self, *args: Any, **kwargs: Any) -> ReadyEnvironment:
        await asyncio.sleep(600)
        return await super()._prepare_environment(*args, **kwargs)


@in_virtual_time
async def test_a_provider_whose_prepare_takes_minutes_passes_the_prepared_environment_item() -> None:
    await check_prepared_environment(with_permissive_policy(_SlowPrepareSandbox()), FAKE_CONFORMANCE_CONFIG)


class _SlowCreateSandbox(FakeSandbox):
    """A provider whose create of a session on a prepared environment takes longer than the retention."""

    create_takes = timedelta(seconds=_SHORT_RETENTION_SECONDS * 1.5)

    async def create_session(self, spec: SandboxSessionSpec) -> KitSandboxSession:
        if spec.prepared_environment is not None:
            self.clock += self.create_takes
        return await super().create_session(spec)


@in_virtual_time
async def test_a_provider_whose_create_outlasts_the_retention_passes_the_prepared_environment_item() -> None:
    sandbox = with_permissive_policy(_SlowCreateSandbox())
    with overridden_settings(sandbox, prepared_environment_retention_seconds=_SHORT_RETENTION_SECONDS):
        await check_prepared_environment(sandbox, FAKE_CONFORMANCE_CONFIG)


# -- the credential channels -----------------------------------------------------------------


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


async def test_a_process_listing_that_fails_is_caught() -> None:
    sandbox = with_permissive_policy(CommandFailingSandbox("sh"))
    with pytest.raises(AssertionError, match="the process listing exited 1: sh: failed"):
        await check_credential_channels_are_invisible(sandbox, fake_config(sandbox))


# The size of the process listing a session of :class:`_ListingPastTheBoundSandbox` writes.
_LISTING_BYTES = 1000


class _ListingPastTheBoundSession(FakeSandboxSession):
    """A session whose process listing writes ``_LISTING_BYTES`` bytes."""

    async def _run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
        stdin: bytes,
        timeout_seconds: float,
    ) -> ExecResult:
        if tuple(argv) == _PROCESS_LIST_ARGV:
            return ExecResult(exit_code=0, stdout="x" * _LISTING_BYTES, stderr="")
        return await super()._run(argv, cwd=cwd, env=env, stdin=stdin, timeout_seconds=timeout_seconds)


class _ListingPastTheBoundSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _ListingPastTheBoundSession


@pytest.mark.parametrize(("overshoot", "dropped"), [(1, "1 byte dropped"), (2, "2 bytes dropped")])
async def test_a_process_listing_past_the_output_bound_is_caught(overshoot: int, dropped: str) -> None:
    sandbox = with_permissive_policy(_ListingPastTheBoundSandbox())
    with (
        overridden_settings(sandbox, exec_output_max_bytes=_LISTING_BYTES - overshoot),
        pytest.raises(AssertionError, match=rf"the process listing passed the exec output bound \({dropped}\)"),
    ):
        await check_credential_channels_are_invisible(sandbox, fake_config(sandbox))


# -- a prepared environment's packages on PATH -------------------------------------------------


class _UnmountedSandbox(FakeSandbox):
    """A provider whose prepare reports nothing mounted, so no session finds the packages."""

    async def _prepare_environment(
        self, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal, *, isolation: SandboxIsolation
    ) -> ReadyEnvironment:
        made = await super()._prepare_environment(definition, cache_key, renew, isolation=isolation)
        return ReadyEnvironment(mount=None, provider_ref=made.provider_ref)


class _UnmountedOnWakeSandbox(FakeSandbox):
    """A provider whose sleep moves what its environment installed away from the mount a wake finds it at."""

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        for mount in list(self.mounted):
            self.mounted[f"{mount}-moved"] = self.mounted.pop(mount)
        return await super()._destroy_compute(provider_ref)


class _ForgetfulSandbox(FakeSandbox):
    """A provider that says every environment it once prepared still stands."""

    async def _environment_stands(self, cache_key: str, environment: ReadyEnvironment) -> bool:
        return True


async def test_a_provider_that_says_a_removed_environment_stands_is_caught() -> None:
    sandbox = with_permissive_policy(_ForgetfulSandbox())
    with pytest.raises(AssertionError, match="whose object is gone did not prepare it again"):
        await check_a_removed_environment_is_prepared_again(sandbox, fake_config(sandbox))


async def test_a_private_directory_that_is_the_temp_folder_is_caught() -> None:
    sandbox = with_permissive_policy(CommandFailingSandbox("sh"))
    with pytest.raises(AssertionError, match="the private directory /private is not one apart from /tmp"):
        await check_the_private_directory_is_not_the_temp_folder(sandbox, fake_config(sandbox))


@pytest.mark.parametrize(("private", "found"), [("own", 0), ("tmp", 1), ("link", 1)])
def test_the_look_tells_a_directory_of_its_own_from_the_temp_folder(tmp_path: Path, private: str, found: int) -> None:
    (tmp_path / "own").mkdir()
    (tmp_path / "tmp").mkdir()
    (tmp_path / "link").symlink_to("tmp")
    script = _NOT_THE_TEMP_FOLDER_SCRIPT.replace("/tmp", f'"{tmp_path}/tmp"')
    ran = subprocess.run(["sh", "-c", script, "sh", str(tmp_path / private)], check=False, timeout=30)
    assert ran.returncode == found


async def test_an_environment_whose_packages_are_not_on_path_is_caught() -> None:
    sandbox = with_permissive_policy(_UnmountedSandbox())
    with pytest.raises(AssertionError, match="did not find its package on PATH: conf-pip-tool exited 127"):
        await check_a_package_on_path(sandbox, fake_config(sandbox))


async def test_a_wake_that_does_not_find_the_packages_again_is_caught() -> None:
    sandbox = with_permissive_policy(_UnmountedOnWakeSandbox())
    with pytest.raises(AssertionError, match="an exec after the wake did not find its package on PATH"):
        await check_the_environment_is_rebuilt_on_a_wake(sandbox, fake_config(sandbox))


async def test_the_fake_passes_the_package_items() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await check_a_package_on_path(sandbox, fake_config(sandbox))
    await check_a_removed_environment_is_prepared_again(sandbox, fake_config(sandbox))
    await check_the_environment_is_rebuilt_on_a_wake(sandbox, fake_config(sandbox))
