"""The ambient seam through which a dispatch's usage is reported.

The platform arms one collector around each dispatch it records; any code running inside that
dispatch — a model client's callback, a tool body — reports the usage it incurred through
:func:`report_dispatch_usage`, and the dispatch's record sums the reports when it ends. A collector
hides the one around it: a nested dispatch that arms its own reports what it collected on to the
dispatch around it. The contract interprets nothing about a report.

The collector is one shared list: a task created inside the armed block runs on a copy of the
context and reports into the same list. Outside any armed dispatch a report is recorded nowhere,
since there is no record to carry it.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from tai42_contract.monitoring.models import TokenUsage

_dispatch_usage: ContextVar[list[TokenUsage] | None] = ContextVar("tai42_dispatch_usage", default=None)


def report_dispatch_usage(usage: TokenUsage) -> None:
    """Add ``usage`` to the open dispatch's collected usage; nothing is recorded when no dispatch collects."""
    collector = _dispatch_usage.get()
    if collector is not None:
        collector.append(usage)


@contextmanager
def collect_dispatch_usage() -> Generator[list[TokenUsage]]:
    """Arm a fresh usage collector for the wrapped dispatch and yield the list the reports land in."""
    collector: list[TokenUsage] = []
    token = _dispatch_usage.set(collector)
    try:
        yield collector
    finally:
        _dispatch_usage.reset(token)


__all__ = ["collect_dispatch_usage", "report_dispatch_usage"]
