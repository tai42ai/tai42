"""The stack the presets' conversions run on: the model-call profile, which loads the tools that convert."""

from __future__ import annotations

from ..model_call.conftest import model_call_memory_stack  # noqa: TID252 the one fixture that boots this profile

__all__ = ["model_call_memory_stack"]
