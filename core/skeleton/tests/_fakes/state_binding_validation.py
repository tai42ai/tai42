"""The state-binding validation seams stubbed to record each binding and raise a chosen error."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_contract.states import StateBinding


def record_binding_validation(monkeypatch: pytest.MonkeyPatch, error: Exception | None) -> list[StateBinding]:
    """Record each binding the seam is asked to validate and attach, then raise ``error`` (or pass)."""
    from tai42_skeleton.tools import state_binding as state_binding_module

    calls: list[StateBinding] = []

    async def _validate_and_attach(app: object, binding: StateBinding) -> None:
        calls.append(binding)
        if error is not None:
            raise error

    monkeypatch.setattr(state_binding_module, "validate_and_attach_binding", _validate_and_attach)
    return calls


def record_binding_and_restore_validation(
    monkeypatch: pytest.MonkeyPatch, error_for: Callable[[StateBinding], Exception | None] | None = None
) -> list[StateBinding]:
    """Record each binding the validate-and-attach and the restore-validation seams are asked about, then raise
    ``error_for(binding)`` when it returns an error (or pass)."""
    from tai42_skeleton.tools import state_binding as state_binding_module

    calls: list[StateBinding] = []

    async def _validate(app: object, binding: StateBinding) -> None:
        calls.append(binding)
        error = error_for(binding) if error_for is not None else None
        if error is not None:
            raise error

    monkeypatch.setattr(state_binding_module, "validate_and_attach_binding", _validate)
    monkeypatch.setattr(state_binding_module, "validate_restored_binding", _validate)
    return calls
