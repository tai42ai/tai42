"""Assertions on the log records a test captured from one logger."""

from __future__ import annotations

import logging

import pytest


def assert_one_error_logged(caplog: pytest.LogCaptureFixture, logger_name: str, detail: str) -> None:
    """Exactly one ERROR record from ``logger_name``, carrying the caught exception, with ``detail`` in the record as
    formatted: its own message and the attached traceback, so ``detail`` is pinned to that record alone."""
    errors = [r for r in caplog.records if r.levelno == logging.ERROR and r.name == logger_name]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert detail in logging.Formatter().format(errors[0])


def assert_one_warning_naming(caplog: pytest.LogCaptureFixture, logger_name: str, *names: str) -> None:
    """Exactly one WARNING record from ``logger_name``, its message naming every one of ``names``."""
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == logger_name]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    for name in names:
        assert name in message


def assert_nothing_logged(caplog: pytest.LogCaptureFixture, logger_name: str) -> None:
    """No record at all from ``logger_name``, at any level."""
    assert [r for r in caplog.records if r.name == logger_name] == []
