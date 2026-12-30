"""The example environment's connector values are ones the settings accept as they stand."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.oauth.redirect import validate_origin_allowed
from tai42_skeleton.connectors.settings import connector_engine_config

_EXAMPLE = Path(__file__).parents[2] / ".env.example"
_KEY = "CONNECTORS_REDIRECT_URI_ALLOWLIST"


def test_the_example_allow_list_admits_the_origins_it_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    line = re.search(rf"^# {_KEY}=(\S*)$", _EXAMPLE.read_text(encoding="utf-8"), re.MULTILINE)
    assert line is not None
    monkeypatch.setenv(_KEY, line.group(1))
    reset_all_settings()
    shown = connector_engine_config().redirect_uri_allowlist_origins
    assert shown
    for origin in shown:
        assert re.fullmatch(r"https?://[^/]+", origin)
        assert validate_origin_allowed(origin) == origin
