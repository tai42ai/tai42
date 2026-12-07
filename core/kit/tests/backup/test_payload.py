"""Backup-section payload reading: the version gate and the timestamp parse."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tai42_kit.backup.payload import BackupPayloadVersionError, payload_timestamp, read_payload_version


@pytest.mark.parametrize("version", [1, 2])
def test_a_supported_version_is_returned(version: int) -> None:
    assert read_payload_version({"version": version}, supported=2, section="alpha") == version


@pytest.mark.parametrize("version", [None, True, False, 0, -1, "1", 1.0])
def test_a_missing_bool_or_non_positive_version_is_refused(version: object) -> None:
    payload = {} if version is None else {"version": version}
    with pytest.raises(BackupPayloadVersionError, match=r"the alpha backup payload carries no valid version"):
        read_payload_version(payload, supported=1, section="alpha")


def test_a_newer_version_is_refused_naming_both_versions() -> None:
    with pytest.raises(BackupPayloadVersionError, match=r"alpha backup payload version 3 is newer .* \(2\)"):
        read_payload_version({"version": 3}, supported=2, section="alpha")


def test_the_version_error_is_a_value_error() -> None:
    assert issubclass(BackupPayloadVersionError, ValueError)


def test_payload_timestamp_parses_an_iso_string() -> None:
    assert payload_timestamp("2026-01-02T03:04:05+00:00") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_payload_timestamp_defaults_a_missing_value_to_now() -> None:
    before = datetime.now(tz=UTC)
    parsed = payload_timestamp(None)
    assert parsed.tzinfo is not None
    assert before <= parsed <= datetime.now(tz=UTC)


def test_payload_timestamp_refuses_a_non_iso_string() -> None:
    with pytest.raises(ValueError, match="Invalid isoformat string"):
        payload_timestamp("not-a-timestamp")
