"""A tool's binding, an MCP server's probe and its health whose failure gives no text: each tells the failure's type."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_skeleton.app.lifecycle.mcp_probe import _failure_message
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.binding.branch import _BranchBindingMixin
from tai42_skeleton.tools.mcp_start import outcome_text

from .._textless_errors import textless_errors


@textless_errors
def test_a_combo_whose_extension_raises(error: Exception) -> None:
    def raises(*args: Any) -> Any:
        raise error

    def refusal(**registry: Any) -> str | None:
        registry = {
            "available_extensions": lambda: [{"name": "shout"}],
            "validate_config": lambda element: None,
        } | registry
        core = SimpleNamespace(_extension_registry=SimpleNamespace(**registry))
        binding = cast(Any, SimpleNamespace(_app=SimpleNamespace(_live_serving_core=core)))
        return _BranchBindingMixin._combo_refusal(binding, "notes", ["shout"], None)

    name = type(error).__name__
    assert refusal(validate_config=raises) == f"extension 'shout' on tool 'notes' cannot bind: {name}"
    assert refusal(validate=raises) == f"extensions on tool 'notes' cannot bind: {name}"


@textless_errors
def test_a_server_s_health_and_its_start_s_outcome(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_health, "_HEALTH", {})
    mcp_health.record_failure("notes", error)
    held = mcp_health.snapshot("notes")["last_error"]
    assert (held["type"], held["message"]) == (type(error).__name__, type(error).__name__)
    assert outcome_text(error) == type(error).__name__


@textless_errors
def test_a_server_s_failed_probe(error: Exception) -> None:
    name = type(error).__name__
    assert _failure_message(error) == name
    assert _failure_message(ExceptionGroup("the start failed", [error, ValueError("no route")])) == (
        f"the start failed: {name}; no route"
    )
