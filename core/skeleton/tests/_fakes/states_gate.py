"""The states feature turned on or off, as the states service's own doors read it."""

from __future__ import annotations

import pytest

from tai42_skeleton.states.service import functions, registration, service


def set_states_service_gate(monkeypatch: pytest.MonkeyPatch, *, configured: bool) -> None:
    """Every door of the states service reads the store as ``configured``."""
    for module in (functions, registration, service):
        monkeypatch.setattr(module, "states_store_configured", lambda: configured)
