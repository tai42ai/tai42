"""Shared fixtures for the chain-discovery suite, and the migration status that reports every chain pending.

Migrate's discovery unites the installed scan with the chains of the plugins the persisted
manifest loads. These suites exercise the installed scan, so they configure an EMPTY
manifest here (no loaded modules); a test reading a manifest file overrides it.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import tai42_kit.db.migrations as kit_migrations
from tai42_kit.db import ComponentStatus, MigrationEntry, discover_migrations

from . import _hook_editable


class _EmptyManifestManager:
    """A config-manager stand-in whose manifest carries no loaded modules."""

    def read_manifest(self) -> dict:
        return {}


@pytest.fixture(autouse=True)
def _empty_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.config import ConfigManagerFactory

    monkeypatch.setattr(ConfigManagerFactory, "create", lambda: _EmptyManifestManager())


@pytest.fixture
def activated_modules_forgotten() -> Iterator[None]:
    """Forget the modules a hook-activated editable install imported, after the test."""
    yield
    _hook_editable.forget_modules()


def report_every_migration_pending(monkeypatch: pytest.MonkeyPatch) -> list[MigrationEntry]:
    """Make the migration status report every discovered migration of each entry pending; returns the entries it
    was asked about, in order."""
    checked: list[MigrationEntry] = []

    async def status(entries: list[MigrationEntry]) -> list[ComponentStatus]:
        checked.extend(entries)
        return [
            ComponentStatus(
                component=entry.component,
                applied_versions=(),
                pending=tuple(discover_migrations(entry.migrations_dir)),
                mismatches=(),
            )
            for entry in entries
        ]

    monkeypatch.setattr(kit_migrations, "migration_status", status)
    return checked
