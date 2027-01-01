"""The ``sandbox_exec`` base tool: run a command in a disposable sandbox session.

A generic, domain-agnostic base tool. It acquires a session through the ONE acquisition
chokepoint (``tai42_app.sandboxes.require_sandbox()`` — a loud ``SandboxUnavailableError``
on every door with no provider), runs ``argv`` in it via ``SandboxSession.exec``, and
returns the :class:`~tai42_contract.sandbox.ExecResult`. A DELIVERY names concrete tools
as PRESETS over it; the base itself carries no domain knowledge.

At load it DECLARES its input-schema support through the ``tai42_app`` handle (so a
preset's ``input_schema`` becomes the exposed tool's input contract, delivered under the
``payload`` arg) and its ``fenced`` registration tier. The ``fenced`` tier is admin-only for
BOTH authoring a ``sandbox_exec`` preset AND running the tool: the generic run-time fence
at the tool-run chokepoint refuses a non-admin on every door, so the base carries no fence
of its own, and a preset authored over it inherits the fence at run time.

The base tool reads NO policy knobs and builds NO policy of its own: it acquires the
session through the SAME kit session-create policy chokepoint, so the platform policy
(the network ceiling, the isolation floor, the durable gate) governs it AUTOMATICALLY.
``isolation`` is LEFT UNSET so it inherits the platform floor; ``network`` defaults to a
FIXED ``"egress"`` (the OPEN default posture, NOT a read of the egress knob) — the kit
create ceiling still loudly rejects anything looser than the operator's egress.

A call that names no ``workspace_key`` creates its ephemeral session on a fresh key of its own,
so concurrent calls never share a session; a persistent call names its key. The teardown is
the destroy that keeps the disks, so a persistent workspace outlives the call. Output past the
exec output bound is the tool's error, never a quietly shorter output.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.byte_text import byte_count_text
from tai42_contract.presets import PresetInputSchemaSupport
from tai42_contract.sandbox import ExecResult, SandboxError, SandboxSessionSpec, SandboxSpecRejectedError
from tai42_contract.tools import FailureState, note_failure_state

# The base-tool argument a preset's validated structured input is delivered under.
_PAYLOAD_ARG = "payload"


@tai42_app.tools.tool(tags={"sandbox"})
async def sandbox_exec(
    argv: list[str],
    *,
    image: str,
    home_path: str,
    payload: dict[str, Any] | None = None,
    network: Literal["none", "internal", "egress"] = "egress",
    cpu: float | None = None,
    memory_mb: int | None = None,
    ttl_seconds: int = 300,
    timeout_seconds: float = 300,
    workspace_key: str | None = None,
    durability: Literal["ephemeral", "persistent"] = "ephemeral",
) -> ExecResult:
    """Run ``argv`` in a disposable sandbox session and return its exit code + output.

    Args:
        argv: The command and its arguments to run to completion.
        image: The exact runnable image reference to run in.
        home_path: The absolute path of the image user's home, where a persistent session's
            home disk is mounted.
        payload: A structured object delivered to the command as JSON on stdin (a preset's
            ``input_schema`` routes its validated object here).
        network: The session network mode; defaults to the OPEN ``egress`` posture. The
            kit create ceiling loudly rejects a value looser than the operator's egress.
        cpu: Optional CPU cap.
        memory_mb: Optional memory cap in MiB.
        ttl_seconds: The session's idle reap deadline in seconds.
        timeout_seconds: The per-``exec`` wall-clock timeout in seconds.
        workspace_key: The session's workspace identity, which a persistent session's disks are
            named from; a persistent call names it, and an ephemeral call that names none
            runs on a fresh key of its own.
        durability: ``ephemeral`` (a scratch workspace) or ``persistent`` (a durable
            workspace, refused loudly by the kit when the operator disabled durable).

    Returns:
        The command's :class:`ExecResult` (exit code, stdout, stderr).

    Raises:
        SandboxSpecRejectedError: The spec is refused, a persistent call naming no
            ``workspace_key`` and a ``home_path`` that is no home among the refusals.
        SandboxError: The command's output passed the exec output bound.
    """
    sandbox = tai42_app.sandboxes.require_sandbox()
    try:
        spec = SandboxSessionSpec(
            image=image,
            home_path=home_path,
            workspace_key=workspace_key,
            durability=durability,
            network=network,
            # Left UNSET so the session inherits the platform isolation floor at the kit
            # create seam; the base tool reads no policy of its own.
            isolation=None,
            cpu=cpu,
            memory_mb=memory_mb,
            ttl_seconds=ttl_seconds,
        )
    except ValidationError as exc:
        raise SandboxSpecRejectedError(f"sandbox_exec spec refused: {exc}") from exc
    stdin = json.dumps(payload).encode() if payload is not None else None
    try:
        session = await sandbox.create_session(spec)
    except Exception:
        note_failure_state(FailureState.NEVER_REACHED)
        raise
    try:
        result = await session.exec(argv, stdin=stdin, timeout_seconds=timeout_seconds)
    except Exception:
        note_failure_state(FailureState.NOT_KNOWN)
        raise
    finally:
        # The destroy that keeps the disks: a persistent workspace outlives the call.
        await session.destroy(remove_workspace=False)
    if result.output_truncated:
        raise SandboxError(
            f"the command's output passed the exec output bound: {byte_count_text(result.output_bytes_dropped)} dropped"
        )
    return result


# Declare the tool mechanisms at load, through the handle (the write-validator pattern):
# a preset's ``input_schema`` becomes the exposed tool's input contract (routed into the
# ``payload`` arg), and the ``fenced`` tier admin-fences both authoring a preset over the
# tool and running it (enforced generically at the tool-run chokepoint).
tai42_app.presets.register_input_schema_support("sandbox_exec", PresetInputSchemaSupport(payload_arg=_PAYLOAD_ARG))
tai42_app.tools.register_tier("sandbox_exec", "fenced")
