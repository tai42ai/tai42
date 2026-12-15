"""The refusal checks of the sandbox conformance suite: the class alone tells a refusal from a failure.

Every refusal the contract names is a :class:`~tai42_contract.sandbox.SandboxRefusedError` carrying
its text: asserted here for a gone session, a facet the provider cannot honour, ``touch`` with no
TTL, a sleep of an ephemeral session, a removal of a held workspace, an act on an ``asleep`` session,
a path outside the workspace or at the platform's marker, and a transfer past the put-file bound.
Every failure of a verb is a :class:`~tai42_contract.sandbox.SandboxError` of no refusal's kind: a
create whose primitive failed, whatever it raised, and a reap whose end of an expired session failed.
"""

from __future__ import annotations

from datetime import timedelta

from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    SandboxEphemeralSleepError,
    SandboxError,
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSessionHasNoTtlError,
    SandboxSessionNotFoundError,
    SandboxSpecRejectedError,
    SandboxWorkspaceHeldBySessionError,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    expect_failure,
    expect_refusal,
    moved_clock,
    overridden_settings,
    persistent_spec,
    raising,
    wrapped_primitive,
)
from tai42_kit.sandbox.conformance_key import drop_key


async def check_refusals(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Each refusal of an ephemeral session's verbs raises its ``SandboxRefusedError`` with its text."""
    await expect_refusal(
        sandbox.get_session("sbx-conf-missing"),
        "a gone session",
        "sandbox session 'sbx-conf-missing' not found",
        refusal=SandboxSessionNotFoundError,
    )
    for spec in config.reject_specs:
        await expect_refusal(
            sandbox.create_session(spec), "a facet the provider cannot honour", refusal=SandboxSpecRejectedError
        )

    no_ttl = await sandbox.create_session(conformance_spec(config, workspace_key="conf-no-ttl", ttl_seconds=None))
    try:
        await expect_refusal(
            no_ttl.touch(), "touch with no TTL", "this session has no TTL", refusal=SandboxSessionHasNoTtlError
        )
        if no_ttl.id in await sandbox.reap():
            raise AssertionError("a session with no TTL was reaped")
    finally:
        await no_ttl.destroy()

    key = "conf-refusals"
    session = await sandbox.create_session(conformance_spec(config, workspace_key=key))
    try:
        await expect_refusal(
            sandbox.sleep_session(session.id),
            "a sleep of an ephemeral session",
            "an ephemeral session cannot sleep: its one disk dies with its compute",
            refusal=SandboxEphemeralSleepError,
        )
        await expect_refusal(
            sandbox.remove_workspace(key),
            "remove_workspace while held",
            f"workspace {key} is held by session {session.id}",
            refusal=SandboxWorkspaceHeldBySessionError,
        )
        await expect_refusal(
            session.get_file("../out.txt"),
            "a path outside the workspace",
            "path ../out.txt leaves the workspace",
            refusal=SandboxPathOutsideWorkspaceError,
        )
        await expect_refusal(
            session.get_file(SESSION_MARKER_NAME),
            "a path at the marker",
            f"path {SESSION_MARKER_NAME} is the platform's",
            refusal=SandboxPlatformPathError,
        )
        with overridden_settings(sandbox, put_file_max_bytes=1):
            await expect_refusal(
                session.put_file("big.bin", b"xx"),
                "a put past the bound",
                "a put of 2 bytes passes the bound 1",
                refusal=SandboxPutFileBoundError,
            )
    finally:
        await session.destroy()


async def check_an_act_on_an_asleep_session(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An act that needs the compute of an ``asleep`` session is refused with the contract's text."""
    key = "conf-refusals-asleep"
    try:
        session = await sandbox.create_session(persistent_spec(config, key))
        await sandbox.sleep_session(session.id)
        text = f"session {session.id} is asleep: its compute is not up"
        exec_in_it = session.exec(["true"], timeout_seconds=30)
        await expect_refusal(exec_in_it, "an exec in an asleep session", text, refusal=SandboxRefusedError)
        get_in_it = session.get_file("x.txt")
        await expect_refusal(get_in_it, "a get_file of an asleep session", text, refusal=SandboxRefusedError)
    finally:
        await drop_key(sandbox, key)


async def check_failures(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A failed primitive raises a ``SandboxError`` of no refusal's kind, the provider's own error among them."""
    for failure in (SandboxError("the conformance suite failed this primitive"), RuntimeError("the suite's own error")):
        with wrapped_primitive(sandbox, "_create_compute", raising(failure)):
            await expect_failure(
                sandbox.create_session(conformance_spec(config, workspace_key="conf-failure")),
                "a create whose primitive failed",
                failure,
            )

    expiring = await sandbox.create_session(conformance_spec(config, workspace_key="conf-reap-failure", ttl_seconds=1))
    try:
        expires_at = (await expiring.info()).expires_at
        if expires_at is None:
            raise AssertionError("a session created with a TTL reports no expires_at")
        failure = SandboxError("the conformance suite failed this end")
        with (
            moved_clock(sandbox, expires_at + timedelta(seconds=1)),
            wrapped_primitive(sandbox, "_destroy_compute", raising(failure)),
        ):
            await expect_failure(sandbox.reap(), "a reap whose end of an expired session failed", failure)
    finally:
        await expiring.destroy()
