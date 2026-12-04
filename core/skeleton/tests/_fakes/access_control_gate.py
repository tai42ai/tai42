"""Turn access control on or off for the write rule, the acting-principal resolution and the tool gate alike."""

from __future__ import annotations

import pytest

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import caller as caller_module
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.operations import _authority as authority
from tai42_skeleton.tools import dispatch_gate

from .ownership_check import set_ownership_gate


def set_access_control(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    """Access control ``enable`` for the ``runs_as`` rule, :func:`resolve_caller`, ownership and the tool gate."""
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=enable))
    monkeypatch.setattr(caller_module, "access_control_settings", lambda: AccessControlSettings(enable=enable))
    monkeypatch.setattr(dispatch_gate, "access_control_settings", lambda: AccessControlSettings(enable=enable))
    set_ownership_gate(monkeypatch, enable=enable)
    monkeypatch.setattr(authority, "access_control_settings", lambda: AccessControlSettings(enable=enable))
