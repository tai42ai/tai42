"""A failure of the work a span covers, recorded on the span and raised on."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from tai42_contract.monitoring import MonitoringLevel

from tai42_kit.monitoring.span_failure import failure_recorded_on


def test_a_failure_is_recorded_on_the_span_and_raised_as_it_is() -> None:
    span, failure = Mock(), ValueError("the store is gone")
    with pytest.raises(ValueError, match="the store is gone") as raised, failure_recorded_on(span):
        raise failure
    assert raised.value is failure
    span.update.assert_called_once_with(level=MonitoringLevel.ERROR, status_message="the store is gone")


def test_work_that_succeeds_leaves_the_span_as_it_is() -> None:
    span = Mock()
    with failure_recorded_on(span):
        pass
    span.update.assert_not_called()
