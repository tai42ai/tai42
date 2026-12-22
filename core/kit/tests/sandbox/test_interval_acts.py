"""The run of an interval act over its items: every item acted on, the failures raised as one after the last."""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import SandboxActsFailedError

from tai42_kit.sandbox.interval_acts import act_on_each


async def test_a_run_with_two_failures_names_the_first_and_raises_both_after_every_item() -> None:
    async def _act(item: str, acts: list[str]) -> None:
        if item.startswith("bad"):
            raise OSError(f"{item} refused")
        acts.append(f"acted on {item}")

    with pytest.raises(SandboxActsFailedError) as failed:
        await act_on_each(["bad-1", "good", "bad-2"], _act, label=lambda item: f"item {item}", what="the run")

    assert str(failed.value).startswith("the run: 2 act(s) failed; the first, item bad-1: OSError('bad-1 refused')")
    assert [str(error) for error in failed.value.exceptions] == ["bad-1 refused", "bad-2 refused"]
    assert failed.value.__notes__ == ["made: acted on good"]
