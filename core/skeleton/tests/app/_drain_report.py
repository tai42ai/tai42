"""The retiring generation's report of work still in flight when its drain budget ran out."""

from __future__ import annotations

import pytest

DRAIN_ERROR = "still in flight after the drain budget"


def drain_errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Every captured log message reporting work still in flight after the drain budget."""
    return [record.getMessage() for record in caplog.records if DRAIN_ERROR in record.getMessage()]
