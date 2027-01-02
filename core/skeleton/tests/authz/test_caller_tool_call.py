"""The request caller's decision on a named tool dispatch: deny, allow and pass-through."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastmcp.tools.base import Tool

import tai42_skeleton.authz.caller as caller_mod
from tai42_skeleton.authz.caller import authorize_caller_tool_call
from tai42_skeleton.authz.resolver import OperationSurfaceUnsettledError
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.operations.registry import OperationRegistry
from tai42_skeleton.tools.binding.preset_tool import PresetTool

from .._fakes.access_control_gate import set_access_control
from .._fakes.caller_identity import bound_request_caller_id


class _FakeTools:
    """A tool surface with no branch, whose live tools are presets over ``wipe`` that take no argument."""

    def base_of(self, name: str) -> str:
        return name

    async def get_tool(self, name: str) -> Any:
        return PresetTool.from_tool(Tool(name="wipe", parameters={"type": "object", "properties": {}}), name=name)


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
        self.tools = _FakeTools()
        self.preset_manager = preset_manager


def _op_registry() -> OperationRegistry:
    reg = OperationRegistry()

    @operation(name="wipe", summary="s", tags=["t"], registry=reg)
    async def wipe(**_):
        return {"ok": True}

    meta = operation_metadata_of(wipe)
    meta.route_template = "/api/things/wipe"
    meta.http_method = "POST"
    reg.record_projected({"wipe"})
    return reg


async def _call(app: _FakeApp, name: str) -> None:
    await authorize_caller_tool_call(name, {}, tools=app.tools, preset_manager=app.preset_manager)


def test_projected_op_denied_without_identity(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    set_access_control(monkeypatch, enable=True)

    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        asyncio.run(_call(_FakeApp(), "wipe"))


def test_projected_op_allowed_when_access_control_disabled(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    set_access_control(monkeypatch, enable=False)

    asyncio.run(_call(_FakeApp(), "wipe"))


def test_a_logged_in_callers_non_operation_tool_takes_no_decision(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    set_access_control(monkeypatch, enable=True)

    with bound_request_caller_id("alice"):
        asyncio.run(_call(_FakeApp(), "some_toolbox_tool"))


def test_a_non_operation_tool_is_refused_with_no_caller_logged_in(monkeypatch):
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    set_access_control(monkeypatch, enable=True)

    with pytest.raises(PermissionDeniedError, match="no caller identity"):
        asyncio.run(_call(_FakeApp(), "some_toolbox_tool"))


def test_an_unclassifiable_dispatch_is_refused_instead_of_passed_through(monkeypatch):
    # Fail-closed: with the registry cleared an absent name says nothing, so passing it
    # through would dispatch a possibly-fenced operation undecided.
    import tai42_skeleton.authz.resolver as resolver_mod

    monkeypatch.setattr(resolver_mod, "operation_registry", OperationRegistry())
    set_access_control(monkeypatch, enable=True)

    with bound_request_caller_id("alice"), pytest.raises(OperationSurfaceUnsettledError, match="retry shortly"):
        asyncio.run(_call(_FakeApp(), "wipe"))


def test_an_unsettled_surface_is_not_refused_when_access_control_disabled(monkeypatch):
    # With access control off nothing is resolved, so an empty surface answers no ``reloading``.
    import tai42_skeleton.authz.resolver as resolver_mod

    monkeypatch.setattr(resolver_mod, "operation_registry", OperationRegistry())
    set_access_control(monkeypatch, enable=False)

    asyncio.run(_call(_FakeApp(), "wipe"))


def test_preset_over_projected_op_resolves_and_runs_authz_on_base(monkeypatch):
    """A preset whose ``base_tool`` is a projected operation resolves to that base op and
    runs ``authz.check`` against the BASE op's metadata, as dispatching the base op directly does."""
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    set_access_control(monkeypatch, enable=True)

    seen: list[str] = []

    async def spy_check(identity, op, arguments, **kwargs):
        seen.append(op.name)

    monkeypatch.setattr(caller_mod, "check", spy_check)

    app = _FakeApp(preset_manager=_FakePresetManager({"my_preset": "wipe"}))

    with bound_request_caller_id("alice"):
        asyncio.run(_call(app, "my_preset"))
        asyncio.run(_call(app, "wipe"))
    assert seen == ["wipe", "wipe"]


def test_preset_over_projected_op_allowed_when_access_control_disabled(monkeypatch):
    """ALLOW parity: with access control disabled, the preset over a projected op is
    allowed — exactly as the base op."""
    import tai42_skeleton.authz.resolver as resolver_mod

    reg = _op_registry()
    monkeypatch.setattr(resolver_mod, "operation_registry", reg)
    set_access_control(monkeypatch, enable=False)

    app = _FakeApp(preset_manager=_FakePresetManager({"my_preset": "wipe"}))
    asyncio.run(_call(app, "my_preset"))
