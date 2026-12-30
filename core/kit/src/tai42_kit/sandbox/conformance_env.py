"""The environment checks of the sandbox conformance suite: the credential channels and the prepared environments.

A secret in a session's ``spec.env``, an exec's ``env`` or an exec's ``stdin`` is readable neither from a
command line inside the session nor from the provider's own description of its objects. The
directory the base-env file stands in is not the temp folder the session's commands use.

A second prepare of one definition returns its name with no work; a prepare's hit and a create naming
the environment each move its ``last_used_at``, so the retention keeps it within a retention of
that use; a slow prepare renews its ``preparing`` claim and a caller meanwhile waits for it; a
claim whose preparer stopped lapses and the next caller prepares; a prepare refused or failed
after its claim was taken removes its claim and raises with its class kept; the retention
removes an environment past it that no row names and keeps one a row names. A provider that
prepares no environment refuses the prepare, its claim removed so the next caller is refused at
once too. A prepared environment whose object is gone from the provider is prepared again at the next
prepare, and a session opens on it. An exec in a session naming the config's template finds each of its
packages on ``PATH``, and finds them again in the compute a wake brings up.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from pydantic import SecretStr
from tai42_contract.byte_text import byte_count_text
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentRef,
    SandboxError,
    SandboxSession,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.claims import Claim
from tai42_kit.sandbox.conformance_harness import (
    KEY_ONLY_ENVIRONMENT,
    EnvironmentTemplate,
    SandboxConformanceConfig,
    conformance_spec,
    delayed,
    environment_template_of,
    expect_refused,
    free_environment_key,
    moment_past_retention,
    moved_clock,
    overridden_settings,
    persistent_spec,
    preceded_by,
    raising,
    recorded,
    runtime_of,
    wrapped_primitive,
)
from tai42_kit.sandbox.conformance_key import drop_key

_SHORT_TIMEOUT_SECONDS = 0.6
# How long a prepare may wait for its key before its work begins; the work itself is the provider's to bound.
_FREE_KEY_WAIT_SECONDS = 30.0
_PREPARE_FAILURE = SandboxError("the conformance suite failed this prepare")


async def check_prepared_environment(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The cache, ``last_used_at`` moved by a use, the ``preparing`` claim renewed and lapsed, the retention."""
    if config.supports.environment is None:
        await expect_refused(sandbox, "prepare_environment", sandbox.prepare_environment(KEY_ONLY_ENVIRONMENT))
        await expect_refused(
            sandbox,
            "prepare_environment",
            asyncio.wait_for(sandbox.prepare_environment(KEY_ONLY_ENVIRONMENT), timeout=5),
        )
        return
    environment = environment_template_of(config).definition
    await _check_a_prepare_that_raises_after_its_claim(sandbox, environment)
    await free_environment_key(sandbox, environment)
    prepares: list[tuple[Any, ...]] = []
    with wrapped_primitive(sandbox, "_prepare_environment", recorded(prepares)):
        first = await sandbox.prepare_environment(environment)
        if await sandbox.prepare_environment(environment) != first or len(prepares) != 1:
            raise AssertionError("a second prepare of one definition prepared it again")
    if first not in await sandbox.list_prepared_environments():
        raise AssertionError("a prepared environment was not listed")
    await _check_a_use_moves_last_used_at(sandbox, config, environment, first)

    await free_environment_key(sandbox, environment)
    prepares.clear()
    with (
        overridden_settings(sandbox, prepare_timeout_seconds=_SHORT_TIMEOUT_SECONDS),
        wrapped_primitive(sandbox, "_prepare_environment", delayed(_SHORT_TIMEOUT_SECONDS * 2)),
        wrapped_primitive(sandbox, "_prepare_environment", recorded(prepares)),
    ):
        await asyncio.gather(sandbox.prepare_environment(environment), sandbox.prepare_environment(environment))
    if len(prepares) != 1:
        raise AssertionError("two callers preparing one key at once did not share one prepare")

    await free_environment_key(sandbox, environment)
    if not await sandbox.environment_ledger.take_free(environment.cache_key, Claim.new(0.1)):
        raise AssertionError("the suite could not plant a stopped preparer's claim")
    ref = await _prepared_after(sandbox, environment, "a lapsed claim")

    session = await sandbox.create_session(_spec_on(config, ref, workspace_key="conf-env"))
    try:
        past_retention = await moment_past_retention(sandbox, ref.cache_key)
        with moved_clock(sandbox, past_retention):
            if ref.cache_key in await sandbox.remove_expired_prepared_environments():
                raise AssertionError("the retention removed an environment a row names")
    finally:
        await session.destroy()
    with moved_clock(sandbox, past_retention):
        if ref.cache_key not in await sandbox.remove_expired_prepared_environments():
            raise AssertionError("the retention did not return as removed an environment past it that no row names")


async def _check_a_prepare_that_raises_after_its_claim(
    sandbox: ManagedSandbox, environment: PreparedEnvironment
) -> None:
    """A prepare refused, then one failed, after its claim was taken: each raises its class, the claim removed."""
    await free_environment_key(sandbox, environment)
    for error in (SandboxSpecRejectedError("the conformance suite refused this prepare"), _PREPARE_FAILURE):
        with wrapped_primitive(sandbox, "_prepare_environment", raising(error)):
            try:
                await sandbox.prepare_environment(environment)
            except SandboxError as raised:
                if type(raised) is not type(error) or str(raised) != str(error):
                    raise AssertionError(
                        f"a prepare that raised after its claim did not keep its class: {raised}"
                    ) from raised
            else:
                raise AssertionError("a prepare whose primitive raised reported done")
        if environment.cache_key in {row.cache_key for row in await sandbox.environment_ledger.list_rows()}:
            raise AssertionError("a prepare that raised after its claim left its claim")
    await _prepared_after(sandbox, environment, "a raised one")


async def _prepared_after(
    sandbox: ManagedSandbox, environment: PreparedEnvironment, before: str
) -> PreparedEnvironmentRef:
    """The environment prepared after ``before``, which holds its key no longer than the wait for the work to begin."""
    async with asyncio.timeout(_FREE_KEY_WAIT_SECONDS) as wait:

        async def _work_begins() -> None:
            wait.reschedule(None)

        with wrapped_primitive(sandbox, "_prepare_environment", preceded_by(_work_begins)):
            ref = await sandbox.prepare_environment(environment)
    if ref.cache_key != environment.cache_key:
        raise AssertionError(f"a prepare after {before} did not prepare the definition")
    return ref


def _spec_on(
    config: SandboxConformanceConfig, environment: PreparedEnvironmentRef, *, workspace_key: str
) -> SandboxSessionSpec:
    """An ephemeral spec on ``environment``."""
    spec = conformance_spec(config, workspace_key=workspace_key)
    return spec.model_copy(update={"image": None, "prepared_environment": environment})


async def _check_a_use_moves_last_used_at(
    sandbox: ManagedSandbox,
    config: SandboxConformanceConfig,
    cached: PreparedEnvironment,
    first: PreparedEnvironmentRef,
) -> None:
    """A hit, then a create naming ``first``, each keep it through a retention run that would remove it unused.

    Each use comes three quarters of a retention after the last, and the retention runs three
    quarters of a retention after it: within the retention of the use, past the retention of the
    use before.
    """
    step = timedelta(seconds=sandbox.sandbox_settings().prepared_environment_retention_seconds * 0.75)
    start = sandbox._now()
    with moved_clock(sandbox, start + step):
        await sandbox.prepare_environment(cached)
    with moved_clock(sandbox, start + step * 2):
        if first.cache_key in await sandbox.remove_expired_prepared_environments():
            raise AssertionError("a prepare's hit did not move last_used_at: the retention removed the environment")
        session = await sandbox.create_session(_spec_on(config, first, workspace_key="conf-env-use"))
    await session.destroy()
    with moved_clock(sandbox, start + step * 3):
        if first.cache_key in await sandbox.remove_expired_prepared_environments():
            raise AssertionError(
                "a create naming a prepared environment did not move its last_used_at: the retention removed it"
            )


_NOT_THE_TEMP_FOLDER_SCRIPT = 'p=$(cd "$1" && pwd -P) && t=$(cd /tmp && pwd -P) && [ "$p" != "$t" ]'

# Every process's command line inside the session, read from ``/proc``.
_PROCESS_LIST_ARGV = ("sh", "-c", "cat /proc/[0-9]*/cmdline 2>/dev/null | tr '\\0' ' '")
_CHANNEL_SECRETS = {"spec": "conf-secret-spec-7c1", "exec": "conf-secret-exec-7c2", "stdin": "conf-secret-stdin-7c3"}


async def check_credential_channels_are_invisible(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A secret in ``spec.env``, an exec's ``env`` and an exec's ``stdin`` is readable from neither reader.

    The readers are every process's command line inside the session and the provider's
    description of the session's objects, both read while the overlay exec is live; an empty
    text from either proves nothing and fails the item.
    """
    session = await sandbox.create_session(
        conformance_spec(config, workspace_key="conf-channels", env={"CONF_SPEC": SecretStr(_CHANNEL_SECRETS["spec"])})
    )
    try:
        holder = await session.exec_start(
            ["cat"], env={"CONF_EXEC": SecretStr(_CHANNEL_SECRETS["exec"])}, timeout_seconds=60
        )
        try:
            await holder.write_stdin(_CHANNEL_SECRETS["stdin"].encode())
            listing = await session.exec(list(_PROCESS_LIST_ARGV), timeout_seconds=30)
            description = await config.describe(await sandbox.read_session(session.id))
        finally:
            await holder.kill()
        if listing.output_truncated:
            raise AssertionError(
                "the process listing passed the exec output bound"
                f" ({byte_count_text(listing.output_bytes_dropped)} dropped), so it proves nothing"
            )
        if listing.exit_code != 0:
            raise AssertionError(f"the process listing exited {listing.exit_code}: {listing.stderr.strip()}")
        for reader, text in (("process list", listing.stdout), ("object description", description)):
            if not text.strip():
                raise AssertionError(f"the {reader} read nothing, so it proves nothing")
            leaked = [channel for channel, secret in _CHANNEL_SECRETS.items() if secret in text]
            if leaked:
                raise AssertionError(f"a secret of the {leaked} channel(s) is readable from the {reader}")
    finally:
        await session.destroy()


async def check_the_private_directory_is_not_the_temp_folder(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """The compute's private directory is not ``/tmp``, which a command may empty.

    The folder is only looked at: a provider whose sessions run on the host shares the host's.
    """
    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-private-dir"))
    try:
        private = (await runtime_of(session)).private_dir_path
        looked = await session.exec(["sh", "-c", _NOT_THE_TEMP_FOLDER_SCRIPT, "sh", private], timeout_seconds=30)
        if looked.exit_code != 0:
            raise AssertionError(f"the private directory {private} is not one apart from /tmp: {looked.stderr.strip()}")
    finally:
        await session.destroy()


async def check_a_package_on_path(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An exec in a session naming the template's environment finds each of its packages on ``PATH``."""
    template = environment_template_of(config)
    ref = await sandbox.prepare_environment(template.definition)
    session = await sandbox.create_session(_spec_on(config, ref, workspace_key="conf-env-path"))
    try:
        await _expect_packages_found(session, template, "an exec in a session naming a prepared environment")
    finally:
        await session.destroy()


async def check_a_removed_environment_is_prepared_again(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A prepare of a ``ready`` environment whose object is gone makes it anew, and a session opens on it."""
    template = environment_template_of(config)
    ref = await sandbox.prepare_environment(template.definition)
    await sandbox._remove_environment(ref.cache_key)
    prepares: list[tuple[Any, ...]] = []
    with wrapped_primitive(sandbox, "_prepare_environment", recorded(prepares)):
        again = await sandbox.prepare_environment(template.definition)
    if again != ref or len(prepares) != 1:
        raise AssertionError("a prepare of an environment whose object is gone did not prepare it again")
    session = await sandbox.create_session(_spec_on(config, ref, workspace_key="conf-env-removed"))
    try:
        await _expect_packages_found(session, template, "an exec on an environment prepared again after its removal")
    finally:
        await session.destroy()


async def check_the_environment_is_rebuilt_on_a_wake(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """The compute a wake brings up over a slept session finds its environment's packages on ``PATH`` again."""
    template = environment_template_of(config)
    ref = await sandbox.prepare_environment(template.definition)
    key = "conf-env-wake"
    spec = persistent_spec(config, key).model_copy(update={"image": None, "prepared_environment": ref})
    session = await sandbox.create_session(spec)
    try:
        await _expect_packages_found(session, template, "an exec before the sleep")
        await sandbox.sleep_session(session.id)
        woken = await sandbox.create_session(spec)
        await _expect_packages_found(woken, template, "an exec after the wake")
    finally:
        await drop_key(sandbox, key)


async def _expect_packages_found(session: SandboxSession, template: EnvironmentTemplate, what: str) -> None:
    for probe in template.probes:
        found = await session.exec(list(probe), timeout_seconds=60)
        if found.exit_code != 0:
            raise AssertionError(
                f"{what} did not find its package on PATH: {' '.join(probe)} exited {found.exit_code}:"
                f" {found.stderr.strip()}"
            )
