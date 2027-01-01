"""The MCP server's typed exception hierarchy, each error stamped with its :class:`ErrorKind`."""

from __future__ import annotations

from tai42_contract.errors import CallerFacingError, ErrorKind


class TaiMCPServerError(Exception):
    """Base error for this MCP server's exception hierarchy."""


class TaiValidationError(TaiMCPServerError, CallerFacingError):
    """Raised when validating tool/extension parameters or return values fails."""

    # A parameter/return-value validation failure is a rejected input.
    __tai_error_kind__ = ErrorKind.BAD_INPUT


class ToolInputRefusedError(TaiMCPServerError):
    """A call's arguments, each taken by its own parameter, that the tool's input as a whole refuses.

    Its text is the refusals, each a rule and the field it names where it names one, no value of them.
    """

    __tai_error_kind__ = ErrorKind.BAD_INPUT


class TurnTimeoutError(TaiMCPServerError):
    """Raised when a synchronous turn exceeds the configured turn timeout."""

    # A turn that overran its timeout budget.
    __tai_error_kind__ = ErrorKind.TIMED_OUT
