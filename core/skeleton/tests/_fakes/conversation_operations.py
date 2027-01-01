"""What the conversations operations read, answered by doubles set on the door modules that read it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from tai42_skeleton.operations.conversations import backend, operator_send, routes


def serve_operations_manager(monkeypatch: pytest.MonkeyPatch, manager: Callable[[], object]) -> None:
    """Have ``manager`` answer the conversations manager every conversations operation reads."""
    for module in (backend, routes):
        monkeypatch.setattr(module, "get_conversations_manager", manager)


def resolve_operations_caller(monkeypatch: pytest.MonkeyPatch, resolve: Callable[[], Awaitable[object]]) -> None:
    """Have ``resolve`` answer the caller of every conversations operation."""
    for module in (routes, operator_send):
        monkeypatch.setattr(module, "resolve_caller", resolve)


def check_route_keys_by(monkeypatch: pytest.MonkeyPatch, check: Callable[..., object]) -> None:
    """Have ``check`` decide whether a route's key may be bound, in place of the pass-role check."""
    monkeypatch.setattr(routes, "assert_runs_as_bindable", check)
