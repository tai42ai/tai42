"""Backup-section payload reading: the version gate and the timestamp parse."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tai42_kit.backup.payload import BackupPayloadVersionError, payload_timestamp, read_payload_version


def test_the_supported_version_is_returned() -> None:
    assert read_payload_version({"version": 2}, supported=2, section="alpha") == 2


@pytest.mark.parametrize("version", [None, True, False, 0, -1, "1", 1.0])
def test_a_missing_bool_or_non_positive_version_is_refused(version: object) -> None:
    payload = {} if version is None else {"version": version}
    with pytest.raises(BackupPayloadVersionError, match=r"the alpha backup payload carries no valid version"):
        read_payload_version(payload, supported=1, section="alpha")


@pytest.mark.parametrize("version", [1, 3])
def test_any_other_version_is_refused_naming_both_versions(version: int) -> None:
    with pytest.raises(
        BackupPayloadVersionError,
        match=rf"the alpha backup payload version {version} is not read by this build, which reads 2$",
    ):
        read_payload_version({"version": version}, supported=2, section="alpha")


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
