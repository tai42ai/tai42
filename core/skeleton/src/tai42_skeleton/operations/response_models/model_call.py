"""Response model of the model-call route: the run's answer or its pause, with the run's figures."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel
from tai42_contract.interactions import RunAsksAnswer, RunParkedAnswer


class ModelCallUsage(BaseModel):
    """The run's figures: its tokens, and its price where the provider reports one."""

    input_tokens: int
    output_tokens: int
    cost_usd: float | None = None


class ModelCallAnswer(BaseModel):
    """A model call's end: ``answer`` where it answered, ``pause`` where it paused; ``run_id`` its row's."""

    run_id: str | None = None
    answer: Any = None
    pause: RunAsksAnswer | RunParkedAnswer | None = None
    usage: ModelCallUsage


__all__ = ["ModelCallAnswer", "ModelCallUsage"]
