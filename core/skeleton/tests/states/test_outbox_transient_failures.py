"""Which failures of a pending save's apply are transient, offline: a retry may pass them, so the row backs off."""

from __future__ import annotations

from psycopg.errors import AdminShutdown
from tai42_contract.errors import CompletionOwedError, ErrorKind
from tai42_contract.states.errors import ValueValidationError

from tai42_skeleton.states.outbox.apply import is_transient


class _KindError(Exception):
    def __init__(self, kind: ErrorKind) -> None:
        super().__init__("x")
        self.__tai_error_kind__ = kind


def test_transient_failures_are_the_timeouts_the_unavailable_and_lost_connections() -> None:
    assert is_transient(AdminShutdown("gone"))
    assert is_transient(_KindError(ErrorKind.UNAVAILABLE))
    assert is_transient(_KindError(ErrorKind.TIMED_OUT))
    assert not is_transient(ValueValidationError("refused"))
    assert not is_transient(_KindError(ErrorKind.CONFLICT))
    assert not is_transient(CompletionOwedError("landed", "owed", ValueError("x")))
