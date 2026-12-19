"""The ambient seam through which a dispatch's usage is reported.

The platform arms one collector around each dispatch it records; any code running inside that
dispatch — a model client's callback, a tool body — reports the usage it incurred through
:func:`report_dispatch_usage`, and the dispatch's record sums the reports when it ends.
:func:`collect_dispatch_usage` hides the collectors around it; a nested dispatch arms
:func:`collect_nested_dispatch_usage`, whose reports reach the collectors around it too, each as it
is made. The contract interprets nothing about a report.

A collector is one shared list: a task created inside the armed block runs on a copy of the
context and reports into the same lists, after the block ended too. Outside any armed dispatch a
report is recorded nowhere, since there is no record to carry it.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from tai42_contract.monitoring.models import TokenUsage

# Every collector a report made here reaches, the outermost first.
_dispatch_usage: ContextVar[tuple[list[TokenUsage], ...]] = ContextVar("tai42_dispatch_usage", default=())


def report_dispatch_usage(usage: TokenUsage) -> None:
    """Add ``usage`` to each open collector it reaches; nothing is recorded when no dispatch collects."""
    for collector in _dispatch_usage.get():
        collector.append(usage)


@contextmanager
def _collecting(around: tuple[list[TokenUsage], ...]) -> Generator[list[TokenUsage]]:
    """Arm a fresh collector beside those ``around`` it."""
    collector: list[TokenUsage] = []
    token = _dispatch_usage.set((*around, collector))
    try:
        yield collector
    finally:
        _dispatch_usage.reset(token)


@contextmanager
def collect_dispatch_usage() -> Generator[list[TokenUsage]]:
    """Arm a fresh usage collector for the wrapped dispatch and yield the list the reports land in.

    The collectors around it get none of them.
    """
    with _collecting(()) as collector:
        yield collector


@contextmanager
def collect_nested_dispatch_usage() -> Generator[list[TokenUsage]]:
    """Arm a fresh usage collector for a nested dispatch and yield its list; each report reaches those around it too."""
    with _collecting(_dispatch_usage.get()) as collector:
        yield collector


__all__ = ["collect_dispatch_usage", "collect_nested_dispatch_usage", "report_dispatch_usage"]
