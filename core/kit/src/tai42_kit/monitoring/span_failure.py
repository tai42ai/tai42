"""How a span says that the work it covers failed."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from tai42_contract.monitoring import MonitoringLevel, Span


@contextmanager
def failure_recorded_on(span: Span) -> Iterator[None]:
    """Record a failure of the body on ``span``, ``ERROR`` with the failure's message, and let it go on."""
    try:
        yield
    except Exception as exc:
        span.update(level=MonitoringLevel.ERROR, status_message=str(exc))
        raise
