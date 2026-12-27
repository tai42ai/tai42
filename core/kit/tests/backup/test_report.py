"""The report a section importer is filling: kept for the restore that runs it, and for no other."""

from __future__ import annotations

import pytest
from tai42_contract.backup import BackupSectionReport

from tai42_kit.backup.report import keeping_report, section_report


def test_the_report_an_importer_fills_outlives_its_failure() -> None:
    with keeping_report() as kept:
        with pytest.raises(ConnectionError):
            _import_that_fails_after_two_records()
        assert kept.report == BackupSectionReport(created=2)


def _import_that_fails_after_two_records() -> None:
    report = section_report(BackupSectionReport())
    report.created += 2
    raise ConnectionError("the store is down")


def test_nothing_is_kept_until_the_importer_makes_its_report() -> None:
    with keeping_report() as kept:
        assert kept.report is None


def test_a_report_made_outside_a_restore_is_answered_and_kept_nowhere() -> None:
    report = BackupSectionReport()
    assert section_report(report) is report
    with keeping_report() as kept:
        assert kept.report is None


def test_a_restore_run_inside_another_keeps_its_own_report() -> None:
    with keeping_report() as outer:
        first = section_report(BackupSectionReport(created=1))
        with keeping_report() as inner:
            second = section_report(BackupSectionReport(created=2))
        assert inner.report is second
        assert outer.report is first
