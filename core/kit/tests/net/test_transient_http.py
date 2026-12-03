"""Reading an HTTP answer's retry hint and whether its status is transient."""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest

from tai42_kit.net.transient_http import is_transient_status, retry_after_seconds

NOW = datetime(2026, 1, 1, 10, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _frozen_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", NOW.timestamp)


def test_an_absent_header_gives_no_hint():
    assert retry_after_seconds(None) is None


@pytest.mark.parametrize(("value", "seconds"), [("0", 0.0), ("7", 7.0), (" 120 ", 120.0)])
def test_delta_seconds_read_as_seconds(value, seconds):
    assert retry_after_seconds(value) == seconds


def test_a_future_http_date_reads_as_the_seconds_until_it():
    assert retry_after_seconds("Thu, 01 Jan 2026 10:00:30 GMT") == 30.0


def test_a_past_http_date_reads_as_no_wait():
    assert retry_after_seconds("Wed, 31 Dec 2025 10:00:00 GMT") == 0.0


@pytest.mark.parametrize("value", ["", "soon", "-5", "1.5", "Thu, 99 Foo 2026"])
def test_a_malformed_value_raises(value):
    with pytest.raises(ValueError, match="Retry-After"):
        retry_after_seconds(value)


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 599])
def test_timeouts_throttles_and_server_errors_are_transient(status):
    assert is_transient_status(status) is True


@pytest.mark.parametrize("status", [200, 301, 400, 401, 403, 404, 409, 422, 600])
def test_every_other_status_is_not_transient(status):
    assert is_transient_status(status) is False
