"""The ``no_database`` fixture leaves no skeleton database configured under every tier."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_kit.db import component_binding_declared, database_configured
from tai42_kit.settings import reset_all_settings

from .._env_gated_tiers import REAL_PG_ENV

if TYPE_CHECKING:
    import pytest


def test_no_database_leaves_no_database_configured_under_the_live_tier(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setenv(REAL_PG_ENV, "1")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "operator")
    monkeypatch.setenv("TAI_DATABASE_OTHER_PG_PASSWORD", "operator")
    monkeypatch.setenv("TAI_DB_BINDING_SESSIONS", "other")
    reset_all_settings()
    assert database_configured("default")

    request.getfixturevalue("no_database")

    reset_all_settings()
    assert (database_configured("default"), database_configured("other"), component_binding_declared("sessions")) == (
        False,
        False,
        None,
    )
