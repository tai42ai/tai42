"""The disk checks of the sandbox conformance suite: the two disks, sleep and wake, and ``remove_workspace``.

Every session's home is at the path its spec names. A persistent session has two disks, the
workspace and the home, which no file verb serves. Both survive its sleep and its reap, and the wake
brings the compute up over them with the new spec: each facet of it the provider offers applied,
each it does not, and each cap its runtime does not hold, refused with the row left asleep.
``remove_workspace`` removes the kept disks of a key no row holds and is refused while one does.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable
from typing import Any

from tai42_contract.sandbox import (
    SandboxError,
    SandboxFileNotFoundError,
    SandboxNetwork,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    KEY_ONLY_ENVIRONMENT,
    SUITE_CPU,
    SUITE_MEMORY_MB,
    SandboxConformanceConfig,
    conformance_spec,
    environment_template_of,
    expect_exec_works,
    expect_file_as_put,
    expect_refusal,
    persistent_spec,
    runtime_of,
    suite_caps_refusal,
)
from tai42_kit.sandbox.conformance_key import (
    drop_key,
    expect_home_file,
    expect_key_state,
    expect_no_home_file,
    key_state,
    write_home_file,
    write_on_disk,
)
from tai42_kit.sandbox.conformance_network import engine_kind_installed, expect_tier_reach, tier_refusal
from tai42_kit.sandbox.kit_session import KitSandboxSession
from tai42_kit.sandbox.ledger import SessionRow

# The tiers a wake moves a session of the suite's own tier to.
_OTHER_TIERS: tuple[SandboxNetwork, ...] = ("none", "internal")

# The homes the home path's check names, neither of them the one the suite's other specs name.
_HOME_PATH = "/home/conf-home-path"
_OTHER_HOME_PATH = "/home/conf-other-home-path"


async def check_the_home_is_served_by_no_file_verb(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A persistent session's home is a disk of its own, at no path a file verb serves."""
    session = await sandbox.create_session(persistent_spec(config, "conf-disk-two"))
    try:
        runtime = await runtime_of(session)
        profile = posixpath.join(runtime.home_path, ".profile")
        await write_on_disk(runtime, profile, "home")
        try:
            await session.get_file(profile)
        except SandboxFileNotFoundError as served:
            raise AssertionError("a file verb reached the home disk") from served
        except SandboxError:
            pass
        else:
            raise AssertionError("a file verb served the home disk")
    finally:
        await session.destroy()


async def check_the_home_is_at_the_spec_s_home_path(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A session's home is at its spec's ``home_path``, of each durability the provider keeps.

    A wake whose spec names another path has the kept home there.
    """
    ephemeral = await sandbox.create_session(
        conformance_spec(config, workspace_key="conf-home-path-e", home_path=_HOME_PATH)
    )
    try:
        await _expect_home_at(ephemeral, _HOME_PATH, "an ephemeral session")
    finally:
        await ephemeral.destroy()
    if not config.check_persistent_survives:
        return
    key = "conf-home-path-p"
    try:
        session = await sandbox.create_session(persistent_spec(config, key, home_path=_HOME_PATH))
        await _expect_home_at(session, _HOME_PATH, "a persistent session")
        await write_home_file(await runtime_of(session), "kept")
        await sandbox.sleep_session(session.id)
        woken = await sandbox.create_session(persistent_spec(config, key, home_path=_OTHER_HOME_PATH))
        await _expect_home_at(woken, _OTHER_HOME_PATH, "a session woken on another home_path")
        clause = "a wake on another home_path did not have the kept home there"
        await expect_home_file(await runtime_of(woken), "kept", clause)
    finally:
        await drop_key(sandbox, key)


async def _expect_home_at(session: KitSandboxSession, home_path: str, what: str) -> None:
    found = (await runtime_of(session)).home_path
    if found != home_path:
        raise AssertionError(f"the home of {what} is at {found}, not at its spec's home_path {home_path}")


async def check_sleep_and_wake_with_the_new_spec(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A slept session keeps its two disks and its row ``asleep``; the create over it is the wake, with the new spec."""
    session = await sandbox.create_session(persistent_spec(config, "conf-sleep", labels={"turn": "one"}))
    await session.put_file("kept.txt", b"kept")
    await write_home_file(await runtime_of(session), "kept")
    await sandbox.sleep_session(session.id)
    await sandbox.sleep_session(session.id)  # idempotent on an asleep row
    slept = await (await sandbox.get_session(session.id)).info()
    if (slept.state, slept.state_cause, slept.state_detail) != ("asleep", "sleep", None):
        raise AssertionError(f"a slept session's row does not read asleep by its sleep: {slept}")
    listed = {info.id: info for info in await sandbox.list_sessions()}
    if listed[session.id].state_cause != "sleep":
        raise AssertionError("list_sessions does not carry the slept row's state_cause")
    woken = await sandbox.create_session(persistent_spec(config, "conf-sleep", labels={"turn": "two"}))
    try:
        if woken.id != session.id:
            raise AssertionError("the wake did not bring back the same ledger row")
        info = await woken.info()
        if info.state != "running" or info.labels != {"turn": "two"}:
            raise AssertionError("the wake did not apply the new spec")
        if (info.state_cause, info.state_detail) != (None, None):
            raise AssertionError("the wake did not clear the row's state_cause and state_detail")
        clause = "a slept session's disk did not survive its sleep"
        await expect_file_as_put(woken, "kept.txt", b"kept", clause)
        await expect_home_file(await runtime_of(woken), "kept", clause)
    finally:
        await woken.destroy()


async def check_a_wake_applies_each_facet_of_the_new_spec(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A wake on another tier, under a cap or on a prepared environment runs on it, or is refused where it is not held.

    The tier's reach is probed where the config gives a network probe, a cap is read where the
    provider reports what its compute runs with, and the environment is read off the row. A refused
    wake leaves the row ``asleep`` as it was.
    """
    key = "conf-wake-facets"
    session = await sandbox.create_session(persistent_spec(config, key))
    try:
        async with engine_kind_installed(sandbox, config):
            for tier in _OTHER_TIERS:
                woken = await _check_wake(
                    sandbox,
                    config,
                    session.id,
                    {"network": tier},
                    reads=lambda row, tier=tier: row.network == tier,
                    refused=tier_refusal(sandbox, config, tier),
                )
                if woken is not None and config.network_probe is not None:
                    await expect_tier_reach(woken, config.network_probe, tier, f"a session woken on the {tier!r} tier")
        await _check_wake(
            sandbox,
            config,
            session.id,
            {"cpu": SUITE_CPU, "memory_mb": SUITE_MEMORY_MB},
            reads=lambda row: (row.cpu, row.memory_mb) == (SUITE_CPU, SUITE_MEMORY_MB),
            refused=suite_caps_refusal(config),
        )
        if config.supports.environment is None:
            environment = KEY_ONLY_ENVIRONMENT
            ref = {"cache_key": environment.cache_key}
            refused = "provider cannot honor prepared_environment: it prepares no environment"
        else:
            environment = environment_template_of(config).definition
            ref = (await sandbox.prepare_environment(environment)).model_dump()
            refused = None
        await _check_wake(
            sandbox,
            config,
            session.id,
            {"image": None, "prepared_environment": ref},
            reads=lambda row: (row.image, row.cache_key) == (None, environment.cache_key),
            refused=refused,
        )
    finally:
        await drop_key(sandbox, key)


async def _check_wake(
    sandbox: ManagedSandbox,
    config: SandboxConformanceConfig,
    session_id: str,
    facet: dict[str, Any],
    *,
    reads: Callable[[SessionRow], bool],
    refused: str | None,
) -> KitSandboxSession | None:
    """Sleep ``session_id`` and wake it with ``facet``: its row ``reads`` it, or the wake is ``refused`` so.

    Return the woken session, ``None`` where the wake is refused.
    """
    row = await sandbox.read_session(session_id)
    await sandbox.sleep_session(session_id)
    asleep = await key_state(sandbox, row.workspace_key)
    asked = persistent_spec(config, row.workspace_key)
    spec = SandboxSessionSpec.model_validate({**asked.model_dump(), **facet})
    what = f"a wake with {sorted(facet)}"
    if refused is not None:
        await expect_refusal(sandbox.create_session(spec), what, refused, refusal=SandboxSpecRejectedError)
        await expect_key_state(sandbox, row.workspace_key, asleep, f"{what} that was refused")
        return None
    woken = await sandbox.create_session(spec)
    if not reads(await sandbox.read_session(woken.id)):
        raise AssertionError(f"{what} did not apply the new spec")
    info = await woken.info()
    for name, cap, reading in (("cpu", spec.cpu, info.cpu), ("memory_mb", spec.memory_mb, info.memory)):
        if cap is not None and reading.value is not None and reading.value != cap:
            raise AssertionError(f"{what} runs with {name} {reading.value}, not {cap}")
    await expect_exec_works(woken, f"an exec after {what}")
    return woken


async def check_remove_workspace(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """``remove_workspace`` removes a rowless key's kept disks, idempotently, and is refused while a row holds it."""
    key = "conf-remove"
    session = await sandbox.create_session(persistent_spec(config, key))
    held = f"workspace {key} is held by session {session.id}"
    await expect_refusal(
        sandbox.remove_workspace(key),
        "remove_workspace while a row holds the key",
        held,
        refusal=SandboxWorkspaceHeldBySessionError,
    )
    await session.put_file("gone.txt", b"gone")
    await write_home_file(await runtime_of(session), "gone")
    await sandbox.sleep_session(session.id)
    await expect_refusal(
        sandbox.remove_workspace(key),
        "remove_workspace while an asleep row holds the key",
        held,
        refusal=SandboxWorkspaceHeldBySessionError,
    )
    await session.destroy(remove_workspace=False)
    if not (await key_state(sandbox, key)).disks_kept:
        raise AssertionError("a destroy that keeps the disks did not record them kept")
    await sandbox.remove_workspace(key)
    await sandbox.remove_workspace(key)  # idempotent on a key with no disks
    if (await key_state(sandbox, key)).disks_kept:
        raise AssertionError("remove_workspace left the record of the key's kept disks")
    fresh = await sandbox.create_session(persistent_spec(config, key))
    try:
        try:
            await fresh.get_file("gone.txt")
        except SandboxFileNotFoundError:
            pass
        else:
            raise AssertionError("remove_workspace left the key's disk")
        await expect_no_home_file(await runtime_of(fresh), "remove_workspace left the key's home")
    finally:
        await fresh.destroy()
