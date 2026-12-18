"""A boot or a reload writes process-global state a test restores with the fixtures below."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.app.reload_gate import reload_gate


def record_reload_gate_at_apply(monkeypatch: pytest.MonkeyPatch, mixin: Any) -> list[bool]:
    """Whether the reload gate read as reloading at each of ``mixin``'s probe-outcome applies; each apply still runs."""
    reloading: list[bool] = []
    apply = mixin._apply_probe_outcome

    async def recording_apply(title, config, outcome, *, awaited):
        reloading.append(reload_gate.reloading)
        return await apply(title, config, outcome, awaited=awaited)

    monkeypatch.setattr(mixin, "_apply_probe_outcome", recording_apply)
    return reloading
