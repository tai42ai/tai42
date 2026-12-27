"""``deployment_settings``: the values stand for the block alone, and what they replaced is back after it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tai42_e2e import restarts
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("no-stack")


def test_the_values_stand_for_the_block_and_what_they_replaced_returns_after_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = SimpleNamespace(env={"KEPT": "before"})
    stack = object.__new__(TaiStack)
    stack.config = SimpleNamespace(env={"KEPT": "before"}, run_backend=False)  # type: ignore[attr-defined]
    stack.specs = {"serve": spec}  # type: ignore[attr-defined]
    restarted: list[dict[str, str]] = []
    monkeypatch.setattr(restarts, "restart", lambda stack, name: restarted.append(dict(stack.specs[name].env)))

    def fail_under_the_values() -> None:
        with restarts.deployment_settings(stack, {"KEPT": "during", "NEW": "during"}):
            assert stack.config.env == {"KEPT": "during", "NEW": "during"}
            raise LookupError

    with pytest.raises(LookupError):
        fail_under_the_values()
    assert restarted == [{"KEPT": "during", "NEW": "during"}, {"KEPT": "before"}]
    assert stack.config.env == {"KEPT": "before"}
