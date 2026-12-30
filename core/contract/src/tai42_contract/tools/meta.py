"""Keys a registrant sets in a tool's ``meta`` and the platform reads, and the extras keys the platform sets."""

from __future__ import annotations

from typing import Final, Literal

from tai42_contract.errors import ErrorKind

TOOL_META_HIDDEN: Final = "tai42/hidden"
"""Value ``True``: the tool declares itself hidden; the tool listing reports the declaration."""

TOOL_META_BADGES: Final = "tai42/badges"
"""A list of the tool's own informational capability badges; the tool listing reports them."""

TOOL_META_CRASH_RESUME: Final = "tai42/crash_resume"
"""Value ``True``: a detached recorded run of this tool (a hook or trigger fire, a background submit) found
lost after a worker crash is resumed instead of left lost."""

TOOL_EXTRA_IDEMPOTENCY_KEY: Final = "tai42/idempotency_key"
"""The extras key under which the platform passes a run's idempotency key: the same value on every
attempt and replay of one logical run, so a tool that declares reading it can make a repeated call a no-op."""

TOOL_META_PAUSES: Final = "tai42/pauses"
"""Value ``True``: this tool can pause — it can return a park signal (``SuspendedInteraction``,
``ResumeBuffered`` or ``ResumeHandedOff``) because it parks, asks, or waits on a participant out of band. A tool
without it never pauses."""

TOOL_META_TURN_TIMEOUT_SECONDS: Final = "tai42/turn_timeout_seconds"
"""A number above 0: the wall-clock seconds one synchronous turn of this tool may take, in place of the
installation's own turn timeout. A call that reads a value the turn timeout setting would refuse raises."""

TOOL_META_RUN_KIND: Final = "tai42/run_kind"
"""The run kind a dispatch of this tool starts, its one declarable value ``"model-call"``. A tool that declares
none starts a ``tool`` run; a registration declaring any other value is refused
(:class:`UndeclarableRunKindError`)."""

ToolRunKind = Literal["tool", "model-call"]
"""The run kind an outermost dispatch of a tool starts: its declared ``TOOL_META_RUN_KIND``, else ``tool``."""

DECLARABLE_RUN_KINDS: Final = frozenset({"model-call"})
"""The values a tool may declare under ``TOOL_META_RUN_KIND``."""


class UndeclarableRunKindError(ValueError):
    """A tool registration declared a ``TOOL_META_RUN_KIND`` value outside :data:`DECLARABLE_RUN_KINDS`."""

    def __init__(self, tool: str, value: object) -> None:
        """Name the tool and the value it declared."""
        self.tool = tool
        super().__init__(
            f"tool {tool!r} declares meta[{TOOL_META_RUN_KIND!r}] = {value!r}; "
            f"the one value a tool may declare is {sorted(DECLARABLE_RUN_KINDS)!r}"
        )


def declared_run_kind(tool: str, meta: dict[str, object] | None) -> ToolRunKind | None:
    """The run kind ``meta`` declares for ``tool``, ``None`` where it declares none.

    Raises :class:`UndeclarableRunKindError` for a declared value outside :data:`DECLARABLE_RUN_KINDS`.
    """
    if meta is None or TOOL_META_RUN_KIND not in meta:
        return None
    value = meta[TOOL_META_RUN_KIND]
    if value not in DECLARABLE_RUN_KINDS:
        raise UndeclarableRunKindError(tool, value)
    return "model-call"


class UndeclaredPauseError(RuntimeError):
    """A tool that does not declare ``TOOL_META_PAUSES`` returned a park signal.

    Stamped ``unknown``: no member of the taxonomy names a registration fault, and ``unknown``
    is never retryable, so no retry policy re-fires the tool body whose park already happened.
    """

    __tai_error_kind__ = ErrorKind.UNKNOWN

    def __init__(self, tool: str) -> None:
        """Name the tool that returned the park signal."""
        self.tool = tool
        super().__init__(
            f"tool {tool!r} returned a park signal but does not declare that it can pause; "
            f"register it with meta={{{TOOL_META_PAUSES!r}: True}}"
        )


__all__ = [
    "DECLARABLE_RUN_KINDS",
    "TOOL_META_BADGES",
    "TOOL_META_CRASH_RESUME",
    "TOOL_META_HIDDEN",
    "TOOL_META_PAUSES",
    "TOOL_META_RUN_KIND",
    "TOOL_META_TURN_TIMEOUT_SECONDS",
    "ToolRunKind",
    "UndeclarableRunKindError",
    "UndeclaredPauseError",
    "declared_run_kind",
]
