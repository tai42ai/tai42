"""The typed errors of the tool-binding engine."""

import logging

from fastmcp.exceptions import ValidationError
from tai42_contract.errors import ErrorKind


class UnknownToolError(Exception):
    """Raised when a tool name is not registered on the live server.

    Carries the missing ``tool_name`` so a caller can build a typed 404/501
    without matching the message text — and so a catch can tell WHICH tool was
    missing.

    A tool body can itself dispatch by name, so an ``UnknownToolError`` escaping a
    RUN may name a DIFFERENT tool than the one the caller asked for; that inner
    failure must surface as its own error, never as "the requested tool does not
    exist". A door catching around a run therefore compares ``tool_name`` before
    answering a 404/501 about the requested tool. A LOOKUP
    (:meth:`ToolBinding.get_tool`, :meth:`ToolBinding.get_client_tools`) only ever
    raises for a name the caller itself asked for — the single requested name, or the
    first missing name of a requested list — so a catch around a lookup needs no such
    comparison.
    """

    # The requested tool name is not registered — a not-found target.
    __tai_error_kind__ = ErrorKind.NOT_FOUND

    def __init__(self, tool_name: str) -> None:
        """Record the missing ``tool_name`` so a caller can tell WHICH tool was not found."""
        super().__init__(f"No such tool: {tool_name}.")
        self.tool_name = tool_name


class ToolArgumentsRefusedError(ValidationError):
    """A call's arguments its tool's signature does not take, refused before the tool's body runs.

    ``tool_name`` is the tool whose arguments were refused: one a tool's body called may be another than the tool
    its caller asked for.
    """

    def __init__(self, tool_name: str, refusals: str) -> None:
        """Word the refusal of ``tool_name``'s arguments by its ``refusals``, each a field and its rule."""
        super().__init__(f"Error calling tool {tool_name!r}: invalid arguments: {refusals}", log_level=logging.WARNING)
        self.tool_name = tool_name


class SchemaSignatureError(ValueError):
    """Raised when an object JSON Schema cannot be presented as a function's named keyword arguments."""


class ExtensionComboRefusedError(ValueError):
    """A dry-run bind refused an extension combo; the message is the refusal, nothing is chained."""
