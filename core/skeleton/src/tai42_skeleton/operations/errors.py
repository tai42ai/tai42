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
partial env+manifest failure into this family, and :func:`translate_channel_refusal` what a call
on a channel refuses. :data:`REFUSAL_ANSWERS_BY_KIND` is the member that answers a refusal
carrying a kind and no status.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import ClassVar

from tai42_contract.channels import ChannelDeliveryError, ChannelInputError
from tai42_contract.errors import ErrorKind, OperationError, UnavailableError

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


#: The typed answer of a refusal that carries no status, by its kind; a kind in no row is no refusal's.
REFUSAL_ANSWERS_BY_KIND: dict[ErrorKind, type[OperationError]] = {
    ErrorKind.BAD_INPUT: BadRequestError,
    ErrorKind.NOT_FOUND: NotFoundError,
    ErrorKind.CONFLICT: ConflictError,
    ErrorKind.UNAVAILABLE: NotSupportedError,
}


def operator_message(exc: BaseException, *, text: str | None = None) -> str:
    """The text an operator reads for ``exc``: its message, then each of its notes.

    Notes (PEP 678, ``add_note``) are context added to an existing error without changing
    it; they are rendered after the message, one per line, in the order they were added, as
    the traceback module prints them. ``text`` stands in for the message when a door shows
    another text for ``exc`` (a wrapper surfacing its cause's text); ``exc``'s notes follow it.
    """
    return "\n".join([str(exc) if text is None else text, *getattr(exc, "__notes__", ())])


@contextmanager
def translate_orphan_env_write(*, taken_back: bool = False) -> Iterator[None]:
    """Map a manifest that was not written after its settings were to :class:`OperationFailedError` (500).

    A partial failure is the deployment's, never a client-input 400. ``taken_back`` is for a door
    whose own unwind takes the settings back before the failure reaches it: the answer then says
    that, in place of what stays stored and of another run.
    """
    try:
        yield
    except OrphanEnvWriteError as exc:
        text = f"{exc.reason}\nThe values given were taken out again." if taken_back and exc.settings else None
        raise OperationFailedError(operator_message(exc, text=text)) from exc


@contextmanager
def translate_channel_refusal() -> Iterator[None]:
    """Map what a call on a channel refuses to the typed error a door answers it with.

    The channel's permanent refusal of the input is a :class:`BadRequestError` (400), a capability it does not
    have a :class:`NotSupportedError` (501). A delivery failure is an ``UnavailableError`` (503) where it may land
    on a retry, carrying the medium's own ``retry_after`` when it named one, and an :class:`UpstreamError` (502)
    where it is permanent.
    """
    try:
        yield
    except ChannelInputError as exc:
        raise BadRequestError(str(exc)) from exc
    except NotImplementedError as exc:
        raise NotSupportedError(str(exc)) from exc
    except ChannelDeliveryError as exc:
        if exc.retryable:
            extra: dict[str, object] | None = {"retry_after": exc.retry_after} if exc.retry_after is not None else None
            raise UnavailableError(str(exc), extra=extra) from exc
        raise UpstreamError(str(exc)) from exc


__all__ = [
    "REFUSAL_ANSWERS_BY_KIND",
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
    "standing_changed_refusal",
    "translate_channel_refusal",
    "translate_orphan_env_write",
]
