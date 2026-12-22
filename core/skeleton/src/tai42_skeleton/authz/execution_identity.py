"""The bound EXECUTION identity a run acts as.

Every door binds it before its run starts, through
:func:`~tai42_skeleton.authz.execution.execution_identity_scope`: the HTTP guard for an
authenticated request, the access-control-off request entry for every request and the stdio
serve for its whole span, a record's or a continuation's bind for a fire, a platform job for
itself. The crash-resume re-drive sets it directly with the rebuilt identity of the run it
re-drives. The tool-dispatch seam decides on it; ``None`` (the default) means the seam's decision
does not run — under a door whose principal is the caller (no caller logged in) the dispatch gate
decides on the request caller instead, which with access control on refuses the dispatch.

DELIBERATELY DISTINCT from the request-scope identity vars —
:func:`~tai42_skeleton.authz.identity.resolve_caller_identity` never reads this one — so a
background identity can never be mistaken for an authenticated caller, or the reverse.
Always release via :func:`reset_execution_identity` on the matching token in a ``finally``.

Release is per-CONTEXT, not global: a task created inside the block runs on a COPY of the
context and keeps the identity for its own lifetime, past the release. A background run that
detaches as a fresh root inherits no such copy and rebinds this identity from a fact its spawner
captured (:class:`~tai42_skeleton.operations.tool_runs.supervisor._SupervisedRunContext`), so the
tool it later runs is authorized as the submitter without depending on an inherited context.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

from tai42_skeleton.authz.identity import CallerIdentity

__all__ = [
    "capture_fire_identity",
    "get_execution_identity",
    "reset_execution_identity",
    "set_execution_identity",
]

_current_execution_identity: ContextVar[CallerIdentity | None] = ContextVar(
    "tai42_current_execution_identity", default=None
)


def get_execution_identity() -> CallerIdentity | None:
    """The execution identity bound to the current run, ``None`` when no door bound one.

    The signal the tool-dispatch seam gates enforcement on.
    """
    return _current_execution_identity.get()


def set_execution_identity(identity: CallerIdentity | None) -> Token[CallerIdentity | None]:
    """Bind ``identity`` as the current run's execution identity.

    Pass the returned token to :func:`reset_execution_identity` to restore the previous value.
    """
    return _current_execution_identity.set(identity)


def reset_execution_identity(token: Token[CallerIdentity | None]) -> None:
    """Restore the execution identity to the value captured in ``token``.

    ``token`` is the one returned by the matching :func:`set_execution_identity` call.
    """
    _current_execution_identity.reset(token)


def capture_fire_identity() -> tuple[str | None, str]:
    """The bound execution identity as ``(user id, fingerprint)`` for a later fire to rebind.

    ``(None, "")`` when none is bound (or it carries no user id): the later fire runs with none.
    """
    identity = get_execution_identity()
    if identity is None or identity.user_id is None:
        return None, ""
    return identity.user_id, identity.key_fingerprint or ""
