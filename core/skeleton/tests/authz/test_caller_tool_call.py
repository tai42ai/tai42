"""The request caller's decision on a named tool dispatch: deny, allow and pass-through."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

import tai42_skeleton.authz.caller as caller_mod
from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz.caller import authorize_caller_tool_call
from tai42_skeleton.authz.resolver import OperationSurfaceUnsettledError
from tai42_skeleton.operations import OperationRegistry, operation
from tai42_skeleton.operations.errors import PermissionDeniedError


class _FakeToolRegistry:
    def base_of(self, name: str) -> str:
        return name


@dataclass
class _Body:
    base_tool: str
    fixed_kwargs: dict[str, Any] = field(default_factory=dict)


class _FakePresetManager:
    """Models ``PresetManager`` for the resolver: a registered preset maps to its
    ``base_tool`` (a projected operation here) and to the kwargs it bakes."""

    def __init__(self, specs: dict[str, str]) -> None:
        self._specs = {n: _Body(base_tool=b) for n, b in specs.items()}

    def is_registered(self, name: str) -> bool:
        return name in self._specs

    def get_spec(self, name: str) -> _Body:
        return self._specs[name]


class _FakeApp:
    """An app exposing the two derivative maps the resolver consults, plus an
    operation registry patched onto the resolver module for the test."""

    def __init__(self, preset_manager: Any = None) -> None:
        self._tool_registry = _FakeToolRegistry()
        self.preset_manager = preset_manager


def _op_registry() -> OperationRegistry:
    reg = OperationRegistry()

    @operation(name="wipe", summary="s", tags=["t"], registry=reg)
    async def wipe(**_):
        return {"ok": True}

    reg.get("wipe").route_template = "/api/things/wipe"
    reg.get("wipe").http_method = "POST"
    return reg


async def _call(app: _FakeApp, name: str) -> None:
    await authorize_caller_tool_call(name, {}, tool_registry=app._tool_registry, preset_manager=app.preset_manager)


def test_projected_op_denied_without_identity(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        asyncio.run(_call(_FakeApp(), "wipe"))


def test_projected_op_allowed_when_access_control_disabled(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings(enable=False))

    asyncio.run(_call(_FakeApp(), "wipe"))


def test_non_operation_tool_passes_through(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    # A tool name that resolves to no operation is not op-authz's concern.
    asyncio.run(_call(_FakeApp(), "some_toolbox_tool"))


def test_an_unclassifiable_dispatch_is_refused_instead_of_passed_through(monkeypatch):
    # Fail-closed: with the registry cleared an absent name says nothing, so passing it
    # through would dispatch a possibly-fenced operation undecided.
    import tai42_skeleton.authz.resolver as resolver_mod

    monkeypatch.setattr(resolver_mod, "operation_registry", OperationRegistry())
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    with pytest.raises(OperationSurfaceUnsettledError, match="retry shortly"):
        asyncio.run(_call(_FakeApp(), "wipe"))


def test_an_unsettled_surface_is_not_refused_when_access_control_disabled(monkeypatch):
    # With access control off nothing is resolved, so a rebuilding surface answers no ``reloading``.
    import tai42_skeleton.authz.resolver as resolver_mod

    monkeypatch.setattr(resolver_mod, "operation_registry", OperationRegistry())
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings(enable=False))

    asyncio.run(_call(_FakeApp(), "wipe"))


def test_preset_over_projected_op_resolves_and_runs_authz_on_base(monkeypatch):
    """A preset whose ``base_tool`` is a projected operation resolves to that base op and
    runs ``authz.check`` against the BASE op's metadata — DENY parity with dispatching the
    base op directly (real check, no identity)."""
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    # Capture which operation metadata the check runs against, delegating to the REAL
    # check so the deny/allow outcome is the base op's, not a stub's.
    seen: list[str] = []
    real_check = caller_mod.check

    async def spy_check(identity, op, arguments, **kwargs):
        seen.append(op.name)
        return await real_check(identity, op, arguments, **kwargs)

    monkeypatch.setattr(caller_mod, "check", spy_check)

    app = _FakeApp(preset_manager=_FakePresetManager({"my_preset": "wipe"}))

    # Dispatching the PRESET denies (no identity) — the base op's decision.
    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        asyncio.run(_call(app, "my_preset"))
    # The check keyed on the BASE op's metadata (name "wipe"), not the preset name.
    assert seen == ["wipe"]

    # Parity: dispatching the base op DIRECTLY denies identically.
    seen.clear()
    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        asyncio.run(_call(app, "wipe"))
    assert seen == ["wipe"]


def test_preset_over_projected_op_allowed_when_access_control_disabled(monkeypatch):
    """ALLOW parity: with access control disabled, the preset over a projected op is
    allowed — exactly as the base op."""
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings(enable=False))

    app = _FakeApp(preset_manager=_FakePresetManager({"my_preset": "wipe"}))
    asyncio.run(_call(app, "my_preset"))
