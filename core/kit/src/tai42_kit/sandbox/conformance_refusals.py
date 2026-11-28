"""The refusal checks of the sandbox conformance suite: the class alone tells a refusal from a failure.

Every refusal the contract names is a :class:`~tai42_contract.sandbox.SandboxRefusedError`
carrying its section's text — a create over a held key, a verb the provider lacks, ``touch`` with
no TTL, ``remove_workspace`` while a row holds the key, a path outside the workspace or at the
platform's marker, a transfer past the put-file bound, a facet the provider cannot honour, a
runtime act on a worker that does not hold the session, a gone session — and every failure of a
verb is a :class:`~tai42_contract.sandbox.SandboxError` of no refusal's kind: a create whose
primitive failed, and a reap whose end of an expired session failed.
"""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import timedelta

from tai42_contract.sandbox import SESSION_MARKER_NAME, SandboxError, SandboxRefusedError

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    moved_clock,
    overridden_settings,
    peer_of,
    raising,
    wrapped_primitive,
)

_FAILURE = SandboxError("the conformance suite failed this primitive")


async def _refusal(call: Awaitable[object], what: str, text: str | None = None) -> None:
    try:
        await call
    except SandboxRefusedError as refused:
        if text is not None and str(refused) != text:
            raise AssertionError(f"the refusal of {what} does not carry the contract's text: {refused}") from refused
        return
    except SandboxError as failed:
        raise AssertionError(f"{what} raised a failure, not a refusal: {failed!r}") from failed
    raise AssertionError(f"{what} was not refused")


async def check_refusals_and_failures(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """Each refusal raises a ``SandboxRefusedError`` with its text; a failed primitive raises no refusal's kind."""
    peer = peer_of(config)
    await _refusal(
        sandbox.get_session("sbx-conf-missing"), "a gone session", "sandbox session 'sbx-conf-missing' not found"
    )
    for spec in config.reject_specs:
        await _refusal(sandbox.create_session(spec), "a facet the provider cannot honour")

    no_ttl = await sandbox.create_session(conformance_spec(config, workspace_key="conf-no-ttl", ttl_seconds=None))
    try:
        await _refusal(no_ttl.touch(), "touch with no TTL", "this session has no TTL")
        if no_ttl.id in await sandbox.reap():
            raise AssertionError("a session with no TTL was reaped")
    finally:
        await no_ttl.destroy()

    session = await sandbox.create_session(conformance_spec(config, workspace_key="conf-refusals"))
    try:
        held_text = "a session is up on workspace conf-refusals"
        await _refusal(
            sandbox.create_session(conformance_spec(config, workspace_key="conf-refusals")), "a held key", held_text
        )
        if "remove_workspace" not in config.refused_verbs:
            await _refusal(sandbox.remove_workspace("conf-refusals"), "remove_workspace while held", held_text)
        await _refusal(session.get_file("../out.txt"), "a path outside the workspace")
        await _refusal(
            session.get_file(SESSION_MARKER_NAME),
            "a path at the marker",
            f"path {SESSION_MARKER_NAME} is the platform's",
        )
        with overridden_settings(sandbox, put_file_max_bytes=1):
            await _refusal(session.put_file("big.bin", b"xx"), "a put past the bound")
        reader = await peer.get_session(session.id)
        await _refusal(reader.exec(["true"], timeout_seconds=30), "a runtime act on a reader's handle")
        for verb in sorted(config.refused_verbs & {"sleep_session"}):
            await _refusal(sandbox.sleep_session(session.id), verb)
    finally:
        await session.destroy()

    with wrapped_primitive(sandbox, "_create_session_resources", raising(_FAILURE)):
        await _failure(
            sandbox.create_session(conformance_spec(config, workspace_key="conf-failure")),
            "a create whose primitive failed",
            _FAILURE,
        )

    expiring = await sandbox.create_session(conformance_spec(config, workspace_key="conf-reap-failure", ttl_seconds=1))
    try:
        expires_at = (await expiring.info()).expires_at
        if expires_at is None:
            raise AssertionError("a session created with a TTL reports no expires_at")
        failure = SandboxError("the conformance suite failed this end")
        with (
            moved_clock(sandbox, expires_at + timedelta(seconds=1)),
            wrapped_primitive(sandbox, "_destroy_session_resources", raising(failure)),
        ):
            await _failure(sandbox.reap(), "a reap whose end of an expired session failed", failure)
    finally:
        await expiring.destroy()


async def _failure(call: Awaitable[object], what: str, failure: SandboxError) -> None:
    """``call`` raises a failure of no refusal's kind: ``failure`` itself, or failures together holding it."""
    try:
        await call
    except SandboxRefusedError as refused:
        raise AssertionError(f"{what} raised a refusal, not a failure: {refused!r}") from refused
    except SandboxError as failed:
        held = isinstance(failed, BaseExceptionGroup) and failed.subgroup(lambda error: error is failure) is not None
        if failed is not failure and not held:
            raise
        return
    raise AssertionError(f"{what} reported done")
