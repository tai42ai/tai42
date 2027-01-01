"""The publishing and the backup settings: their env names, their defaults and the values they refuse."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_kit.settings import registered_settings

from tai42_skeleton.backup.settings import BackupSettings
from tai42_skeleton.publications.settings import PublicationsSettings


def test_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TAI_PUBLICATIONS_DOMAIN", "TAI_PUBLICATIONS_START_TIMEOUT_SECONDS", "TAI_BACKUP_MAX_ARCHIVE_BYTES"):
        monkeypatch.delenv(name, raising=False)
    settings = PublicationsSettings()
    assert (settings.domain, settings.start_timeout_seconds) == (None, 60)
    assert BackupSettings().max_archive_bytes == 68719476736


def test_the_env_names_bind_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_PUBLICATIONS_DOMAIN", "Pages.Example.NET")
    monkeypatch.setenv("TAI_PUBLICATIONS_START_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("TAI_BACKUP_MAX_ARCHIVE_BYTES", "1024")
    settings = PublicationsSettings()
    assert (settings.domain, settings.start_timeout_seconds) == ("pages.example.net", 5)
    assert BackupSettings().max_archive_bytes == 1024


@pytest.mark.parametrize(
    "value", ["https://example.net", "example.net:8000", "example.net/x", "127.0.0.1", "::1", "example.net."]
)
def test_a_publish_domain_that_is_no_bare_host_name_is_refused(value: str) -> None:
    with pytest.raises(ValidationError, match="TAI_PUBLICATIONS_DOMAIN"):
        PublicationsSettings(domain=value)


@pytest.mark.parametrize("name", ["PublicationsSettings", "BackupSettings"])
def test_a_reload_takes_a_new_value_live(name: str) -> None:
    assert next(info for info in registered_settings() if info.name == name).reload_class == "hot"
