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

tai42_app.bind(instance.build_app())


def record_reload_gate_at_apply(monkeypatch: pytest.MonkeyPatch, mixin: Any) -> list[bool]:
    """Whether the reload gate read as reloading at each of ``mixin``'s probe-outcome applies; each apply still runs."""
    reloading: list[bool] = []
    apply = mixin._apply_probe_outcome

    async def recording_apply(title, config, outcome, *, awaited):
        reloading.append(reload_gate.reloading)
        return await apply(title, config, outcome, awaited=awaited)

    monkeypatch.setattr(mixin, "_apply_probe_outcome", recording_apply)
    return reloading
