"""The failures of the lifecycle handlers a boot or a rebuild runs, and of a tool reload."""

from collections.abc import Iterable

from tai42_contract.errors import CallerFacingError

from tai42_skeleton.operations.errors import operator_message


class UnknownToolKindError(ValueError):
    """A tool reload or remove named a kind no reloader is registered for."""

    def __init__(self, kind: str, kinds: Iterable[str]) -> None:
        """Name ``kind`` and the ``kinds`` that have a reloader."""
        super().__init__(f"unknown tool kind {kind!r}; the kinds are: {', '.join(sorted(kinds))}")


class LifecycleHandlersError(RuntimeError):
    """One or more lifecycle handlers raised; ``errors`` pairs each handler's name with its error."""

    def __init__(self, errors: list[tuple[str, Exception]]) -> None:
        """Name every failed handler with its error in the message."""
        super().__init__("lifecycle handlers failed: " + ", ".join(f"{name}: {exc!r}" for name, exc in errors))
        self.errors = tuple(errors)

    def caller_text(self) -> str | None:
        """The text of every handler error written for the caller, one per line; ``None`` when there is none."""
        return "\n".join(str(exc) for _, exc in self.errors if isinstance(exc, CallerFacingError)) or None


def start_failure_caller_text(failure: BaseException) -> str | None:
    """The text of ``failure``, what a start or a rebuild raised, where it is written for the caller; else ``None``.

    That is a :class:`~tai42_contract.errors.CallerFacingError` with its notes, and what a lifecycle
    handler wrote for the caller (:meth:`LifecycleHandlersError.caller_text`). Any other failure may
    carry internal detail (a store's host, a setting's value).
    """
    if isinstance(failure, LifecycleHandlersError):
        text = failure.caller_text()
        return None if text is None else operator_message(failure, text=text)
    return operator_message(failure) if isinstance(failure, CallerFacingError) else None
