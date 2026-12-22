"""A preset's output stages over a value, each output map held to a value every door can write."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tai42_contract.presets import PresetOutputStage
from tai42_kit.presets import PresetOutputError, run_output_stage

from tai42_skeleton.tools.run_value import find_unencodable_place


async def apply_output_stages(stages: Sequence[PresetOutputStage], value: Any) -> Any:
    """``value`` with each of ``stages`` applied in order; the first :class:`PresetOutputError` stops them.

    A stage's own refusal is one, and so is an output map's value that holds a place no door can write, named by it.
    """
    for stage in stages:
        value = await run_output_stage(stage, value)
        if stage.output_map is None:
            continue
        place = find_unencodable_place(value)
        if place is not None:
            raise PresetOutputError(
                f"preset {stage.preset!r} output map made a result that cannot be JSON-encoded at {place}",
                preset=stage.preset,
            )
    return value


__all__ = ["apply_output_stages"]
