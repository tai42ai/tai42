"""The audit lines a test captured, and the shape of a refusal's line."""

from __future__ import annotations

import re

import pytest

# A refusal audit line: an audit line's shape with an optional trailing ``reason=`` (the denial
# cause), ``None`` when the refusal had no cause.
AUDIT_REJECT_LINE = re.compile(
    r"^audit: principal=(?P<principal>\S+) method=(?P<method>\S+) route=(?P<route>\S+) "
    r"status=(?P<status>\d+) duration_ms=(?P<duration_ms>\d+) ts=(?P<ts>\S+)"
    r"(?: reason=(?P<reason>\S+))?$"
)


def audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Every captured audit line, in order."""
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith("audit: ")]


def only_audit_line(caplog: pytest.LogCaptureFixture, pattern: re.Pattern[str]) -> re.Match[str]:
    """The one captured audit line, matched whole by ``pattern``."""
    lines = audit_lines(caplog)
    assert len(lines) == 1, lines
    match = pattern.fullmatch(lines[0])
    assert match is not None, lines[0]
    return match
