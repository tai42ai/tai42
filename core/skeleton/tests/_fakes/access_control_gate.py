"""Turn access control on or off for the write rule and the acting-principal resolution alike."""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.operations import _authority as authority

from .ownership_check import set_ownership_gate


def set_access_control(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """Access control ``enable`` for the ``runs_as`` write rule, :func:`resolve_caller` and the ownership rule."""
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=enable))
    set_ownership_gate(monkeypatch, enable=enable)
    monkeypatch.setattr(authority, "access_control_settings", lambda: AccessControlSettings(enable=enable))
