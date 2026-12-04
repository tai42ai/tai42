"""The typed error vocabulary the operations layer raises.

An operation raises one of these instead of returning an HTTP response: each
class declares the HTTP status the route adapter maps it to, and the tool
projection surfaces the same message as a loud ``ToolError``. The classification
(an unknown resource is a ``404``, a rejected body is a ``422``) lives on the
operation as a typed raise, so the same decision serves the route, the CLI, and
the projected tool. The base ``OperationError`` and its ``503`` member
``UnavailableError`` are the contract's (``tai42_contract.errors``).
:func:`operator_message` is the text an operator reads for any exception a door
renders into the error envelope; :func:`translate_orphan_env_write` maps the config pipeline's
partial env+manifest failure into this family.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import ClassVar

from fastmcp.exceptions import ToolError
from tai42_contract.errors import ErrorKind, OperationError

from tai42_skeleton.config.errors import OrphanEnvWriteError


class ValidationRejectedError(OperationError):
    """The request was well-formed but failed the operation's own validation."""

    status: ClassVar[int] = 422
    # A rejected body/input.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.BAD_INPUT


class BadRequestError(OperationError):
    """The request was malformed and could not be processed."""

    status: ClassVar[int] = 400
    # A malformed request.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.BAD_INPUT


class NotFoundError(OperationError):
    """The addressed resource does not exist."""

    status: ClassVar[int] = 404
    # The addressed resource does not exist.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.NOT_FOUND


class PayloadTooLargeError(OperationError):
    """The request body (or query string) exceeded the configured byte cap.

    The ``413`` a door answers when a caller's payload is rejected on ACTUAL
    bytes before it is parsed — never truncated, always loud.
    """

    status: ClassVar[int] = 413
    # An over-cap payload is a rejected input.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.BAD_INPUT


class PermissionDeniedError(OperationError):
    """The caller is authenticated but not authorized for this operation.

    The single denial type both edges share: the route adapter is never the
    raiser (the HTTP middleware owns the route edge), but the tool edge's
    decision raises it, surfaced at the MCP edge as a ``ToolError`` while the
    route edge maps it to the same ``403`` the middleware already emits.
    """

    status: ClassVar[int] = 403
    # An authorization denial.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAUTHORIZED


def standing_changed_refusal() -> PermissionDeniedError:
    """The refusal of a caller that lost its standing after its request was admitted: disabled, removed or unpoliced."""
    return PermissionDeniedError("access denied: principal standing changed during the request")


class ForbiddenError(OperationError):
    """The authenticated caller is not authorized for this operation by the operation's OWN rules.

    An ownership/administration gate the operation enforces on itself (e.g. a
    non-admin acting on a key it does not own, or a non-admin reaching an
    admin-only policy-administration door).

    Distinct from :class:`PermissionDeniedError`, which is the shared route-edge/tool-edge
    denial the access-control middleware and the tool edge's decision raise: this ``403``
    is an in-operation business-authorization decision the operation itself makes and
    the adapter maps to a ``403`` response.
    """

    status: ClassVar[int] = 403
    # An authorization denial.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAUTHORIZED


class ConflictError(OperationError):
    """The operation conflicts with the current state of the resource."""

    status: ClassVar[int] = 409
    # A state conflict.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.CONFLICT


class LimitReachedError(OperationError):
    """A count a limit bounds is already at the limit, so the act that would add one is refused (429)."""

    status: ClassVar[int] = 429
    # The act conflicts with the caller's own state: they hold as many as they may.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.CONFLICT


class PreconditionFailedError(OperationError):
    """A precondition on the current resource state was not met (412).

    A destructive change the caller must explicitly confirm was requested without that
    confirmation — a state-record migrate that would narrow the schema without a
    transform or a drop confirmation. The caller re-issues with the confirmation once
    the precondition is understood; distinct from a plain :class:`ConflictError`, which
    the caller cannot resolve by confirming.
    """

    status: ClassVar[int] = 412
    # A precondition on the current state — nearest transport-neutral fit is CONFLICT.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.CONFLICT


class NotSupportedError(OperationError):
    """The operation needs a capability this deployment does not provide.

    The ``501`` a fleet door answers when no backend plugin is registered, or a
    channel that cannot deliver a notification — a capability the deployment
    lacks, distinct from a transient outage (``503``) or an upstream failure
    (``502``).
    """

    status: ClassVar[int] = 501
    # Judgment call: a missing capability has no dedicated kind; UNAVAILABLE (like a
    # 503) is the closest transport-neutral fit — the capability is not here to serve.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE


class UpstreamError(OperationError):
    """An upstream dependency the operation delegates to failed.

    The ``502`` a door answers when a fleet op (or a channel send) reaches its
    dependency but the dependency fails — the failure is reported with the
    dependency's own message, never swallowed.
    """

    status: ClassVar[int] = 502
    # A delegated-to dependency failed.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UPSTREAM_ERROR


class OperationFailedError(OperationError):
    """The operation was reached but failed while executing."""

    status: ClassVar[int] = 500
    # An internal execution failure (500) — an upstream/internal fault.
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UPSTREAM_ERROR


def operator_message(exc: BaseException, *, text: str | None = None) -> str:
    """The text an operator reads for ``exc``: its message, then each of its notes.

    Notes (PEP 678, ``add_note``) are context added to an existing error without changing
    it; they are rendered after the message, one per line, in the order they were added, as
    the traceback module prints them. ``text`` stands in for the message when a door shows
    another text for ``exc`` (a wrapper surfacing its cause's text); ``exc``'s notes follow it.
    """
    return "\n".join([str(exc) if text is None else text, *getattr(exc, "__notes__", ())])


@contextmanager
def refusals_as_tool_errors() -> Iterator[None]:
    """Raise an operation's refusal inside the block as the tool error of its words, its status left behind."""
    try:
        yield
    except OperationError as exc:
        raise ToolError(exc.message) from exc


@contextmanager
def translate_orphan_env_write() -> Iterator[None]:
    """Map a combined env+manifest orphan-env-write failure to a typed 500 operation error.

    Maps :class:`~tai42_skeleton.config.errors.OrphanEnvWriteError` to
    :class:`OperationFailedError` (500).

    The one shared translation every door that crosses the combined env+manifest seam
    wraps around its call: the marketplace's install and update of an item that takes env,
    and ``set_mcp_secret_env``. The error is a partial failure — the env write STANDS as an
    inert, re-runnable orphan — so it is LOUD (a 500), never folded into a client-input
    400.
    """
    try:
        yield
    except OrphanEnvWriteError as exc:
        raise OperationFailedError(str(exc)) from exc


__all__ = [
    "BadRequestError",
    "ConflictError",
    "ForbiddenError",
    "LimitReachedError",
    "NotFoundError",
    "NotSupportedError",
    "OperationFailedError",
    "PayloadTooLargeError",
    "PermissionDeniedError",
    "UpstreamError",
    "ValidationRejectedError",
    "operator_message",
    "refusals_as_tool_errors",
    "standing_changed_refusal",
    "translate_orphan_env_write",
]
