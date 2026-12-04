"""The request caller's decision on a named tool dispatch: deny, allow and pass-through."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id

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


@contextmanager
def _logged_in(user_id: str) -> Iterator[None]:
    """The request caller ``user_id``, bound as the guard binds an authenticated request's."""
    token = set_request_user_id(user_id)
    try:
        yield
    finally:
        reset_request_user_id(token)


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


def test_a_logged_in_callers_non_operation_tool_takes_no_decision(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    with _logged_in("alice"):
        asyncio.run(_call(_FakeApp(), "some_toolbox_tool"))


def test_a_non_operation_tool_is_refused_with_no_caller_logged_in(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        asyncio.run(_call(_FakeApp(), "some_toolbox_tool"))


def test_an_unclassifiable_dispatch_is_refused_instead_of_passed_through(monkeypatch):
    # Fail-closed: with the registry cleared an absent name says nothing, so passing it
    # through would dispatch a possibly-fenced operation undecided.
    import tai42_skeleton.authz.resolver as resolver_mod

    monkeypatch.setattr(resolver_mod, "operation_registry", OperationRegistry())
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    with _logged_in("alice"), pytest.raises(OperationSurfaceUnsettledError, match="retry shortly"):
        asyncio.run(_call(_FakeApp(), "wipe"))


def test_an_unsettled_surface_is_not_refused_when_access_control_disabled(monkeypatch):
    # With access control off nothing is resolved, so a rebuilding surface answers no ``reloading``.
    import tai42_skeleton.authz.resolver as resolver_mod

    monkeypatch.setattr(resolver_mod, "operation_registry", OperationRegistry())
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings(enable=False))

    asyncio.run(_call(_FakeApp(), "wipe"))


def test_preset_over_projected_op_resolves_and_runs_authz_on_base(monkeypatch):
    """A preset whose ``base_tool`` is a projected operation resolves to that base op and
    runs ``authz.check`` against the BASE op's metadata, as dispatching the base op directly does."""
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings())

    seen: list[str] = []

    async def spy_check(identity, op, arguments, **kwargs):
        seen.append(op.name)

    monkeypatch.setattr(caller_mod, "check", spy_check)

    app = _FakeApp(preset_manager=_FakePresetManager({"my_preset": "wipe"}))

    with _logged_in("alice"):
        asyncio.run(_call(app, "my_preset"))
        asyncio.run(_call(app, "wipe"))
    assert seen == ["wipe", "wipe"]


def test_preset_over_projected_op_allowed_when_access_control_disabled(monkeypatch):
    """ALLOW parity: with access control disabled, the preset over a projected op is
    allowed — exactly as the base op."""
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    monkeypatch.setattr(caller_mod, "access_control_settings", lambda: AccessControlSettings(enable=False))

    app = _FakeApp(preset_manager=_FakePresetManager({"my_preset": "wipe"}))
    asyncio.run(_call(app, "my_preset"))
