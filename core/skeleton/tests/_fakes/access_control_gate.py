"""Turn access control on or off: for every reader of the access-control settings, or for one rule's readers alone."""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.settings import AccessControlSettings, access_control_settings
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.operations import _authority as authority

from .ownership_check import set_ownership_gate


def set_access_control(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """Access control ``enable`` for the rest of the test: one settings object, read by every module alike."""
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "true" if enable else "false")
    access_control_settings.cache_clear()


def set_execution_gate(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """Access control ``enable`` for the ``runs_as`` write rule and the ownership rule."""
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=enable))
    set_ownership_gate(monkeypatch, enable=enable)


def set_caller_resolution_gate(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """Access control ``enable`` for :func:`resolve_caller` and the ownership rule."""
    monkeypatch.setattr(authority, "access_control_settings", lambda: AccessControlSettings(enable=enable))
    set_ownership_gate(monkeypatch, enable=enable)
