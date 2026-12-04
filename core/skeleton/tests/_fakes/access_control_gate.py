"""Turn access control on or off for every reader of the access-control settings, whatever the host's own value."""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.settings import access_control_settings


def set_access_control(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """Access control ``enable`` for the rest of the test: one settings object, read by every module alike."""
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "true" if enable else "false")
    access_control_settings.cache_clear()
