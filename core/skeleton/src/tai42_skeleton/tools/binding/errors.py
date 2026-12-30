"""The typed errors of the tool-binding engine."""

from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError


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


class UnreachedToolError(UnknownToolError, OperationError):
    """The dispatch gate's refusal of a tool the dispatch may not name, whatever the cause.

    Its words are the one answer ``unknown tool: <name>``, or ``words`` for a name a record holds
    that names something deleted.
    """

    status: ClassVar[int] = 404
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.NOT_FOUND

    def __init__(self, tool_name: str, words: str | None = None) -> None:
        """Refuse the dispatch of ``tool_name``, in ``words`` where they say more than the one answer."""
        OperationError.__init__(self, words or f"unknown tool: {tool_name}")
        self.tool_name = tool_name


class SchemaSignatureError(ValueError):
    """Raised when an object JSON Schema cannot be presented as a function's named keyword arguments."""


class ExtensionComboRefusedError(ValueError):
    """A dry-run bind refused an extension combo; the message is the refusal, nothing is chained."""
