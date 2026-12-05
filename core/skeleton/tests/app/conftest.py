"""Bind the process app singleton before this directory's test modules import.

Router modules resolve routes against the ``tai42_app`` handle at import time, exactly
as external plugins do; the runtime imports them only after ``start()`` binds the handle.
The facet-door test modules here import the routers at collection to compare the
in-process and HTTP doors, so mirror that order: bind the singleton first.

A boot or a reload writes process-global state a test restores with the fixtures below.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.app.route_registry import route_registry

tai42_app.bind(instance.build_app())


@pytest.fixture
def route_registry_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the process-global route registry a copy of its records for the test.

    The registry dedups and is never cleared, so a route a boot or a reload adds would
    otherwise outlive the test.
    """
    monkeypatch.setattr(route_registry, "_routes", dict(route_registry._routes))
    monkeypatch.setattr(route_registry, "_control_plane_mount", route_registry._control_plane_mount)


def record_reload_gate_at_apply(monkeypatch: pytest.MonkeyPatch, mixin: Any) -> list[bool]:
    """Whether the reload gate read as reloading at each of ``mixin``'s probe-outcome applies; each apply still runs."""
    reloading: list[bool] = []
    apply = mixin._apply_probe_outcome

    async def recording_apply(title, config, outcome, *, awaited):
        reloading.append(reload_gate.reloading)
        return await apply(title, config, outcome, awaited=awaited)

    monkeypatch.setattr(mixin, "_apply_probe_outcome", recording_apply)
    return reloading
