"""``deployment_settings``: the values stand for the block alone, and what they replaced is back after it."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_e2e import restarts
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.topology import _ProcSpec

from ._unbooted_stack import UnbootedStack, unbooted_config

pytestmark = pytest.mark.needs("no-stack")


def test_the_values_stand_for_the_block_and_what_they_replaced_returns_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stack = UnbootedStack(unbooted_config(env={"KEPT": "before"}), HarnessSettings())
    stack.specs = {"serve": _ProcSpec(name="serve", argv=[], cwd=tmp_path, env={"KEPT": "before"}, log_path=tmp_path)}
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
