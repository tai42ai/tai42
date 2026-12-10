"""A door's declared result check, as the platform deposits it for the run that applies it.

A door that initiates a run may declare a :class:`~tai42_contract.tools.ResultCheck` over the
result the run hands back. The run's executing runtime applies the deposited check before it
commits any staged write, so a result the door would refuse leaves nothing committed. What the
door receives is the run's value after the output stages that still map it once the run returns;
:func:`terminal_result_check` composes those stages before the door's check, so the check judges
the value the door will read.

A run resumed with no live receiver delivers its terminal to its stored delivery address. The
platform declares, per delivery tool, the factory that builds the check its delivery applies to
that terminal (:func:`declare_completion_check`), and the receiver-less drive applies the check
the run's address yields (:func:`completion_check_for`).

A refusal reaches the door as the run's failed terminal: :func:`apply_result_check` raises it as
:class:`~tai42_contract.interactions.RunTerminalFailed` carrying
:func:`~tai42_contract.tools.result_refused_outcome`, the failure every door already handles, or,
for an output stage's refusal, :func:`~tai42_contract.presets.preset_output_failed_outcome`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tai42_contract.interactions import DeliveryAddress, RunTerminalFailed
from tai42_contract.presets import preset_output_failed_outcome
from tai42_contract.tools import ResultCheck, ResultRefused, result_refused_outcome
from tai42_kit.presets import PresetOutputError, run_output_stages

from tai42_skeleton.tools.run_value import tool_run_value
from tai42_skeleton.tools.stage_frames import pending_terminal_stages

__all__ = [
    "CompletionCheckFactory",
    "apply_result_check",
    "completion_check_for",
    "declare_completion_check",
    "drive_result_check",
    "terminal_result_check",
]

CompletionCheckFactory = Callable[[DeliveryAddress], ResultCheck | None]
"""Builds, from a run's delivery address, the check its delivery tool applies to the terminal; ``None`` for none."""

# Keyed by the delivery tool's registered name.
_COMPLETION_CHECKS: dict[str, CompletionCheckFactory] = {}


def declare_completion_check(target_name: str, factory: CompletionCheckFactory) -> None:
    """Declare ``factory`` as the result-check builder of the delivery tool ``target_name``.

    A later declaration for the same name replaces the earlier one.
    """
    _COMPLETION_CHECKS[target_name] = factory


def completion_check_for(delivery: DeliveryAddress | None) -> ResultCheck | None:
    """The check the delivery of ``delivery``'s terminal applies, or ``None`` when its tool declares none."""
    if delivery is None or delivery.tool is None:
        return None
    factory = _COMPLETION_CHECKS.get(delivery.tool)
    return factory(delivery) if factory is not None else None


class _OutputStageRefused(ResultRefused):
    """A :class:`~tai42_contract.tools.ResultRefused` an output stage raised, naming its preset."""

    def __init__(self, preset: str, reason: str) -> None:
        super().__init__(reason)
        self.preset = preset


def terminal_result_check(tool_name: str, door_check: ResultCheck | None) -> ResultCheck:
    """The judgement of what the door receives from a run of ``tool_name`` that returns a result.

    The result is reduced to the value a run of ``tool_name`` returns, then mapped by the output
    stages pending for the run when the check is applied
    (:func:`~tai42_skeleton.tools.stage_frames.pending_terminal_stages`), in the order they apply
    after the run; a stage's refusal is a :class:`~tai42_contract.tools.ResultRefused` carrying the
    stage's text. ``door_check``, when the door declares one, then judges the mapped value.
    """

    async def check(result: Any, /) -> None:
        value = tool_run_value(tool_name, result)
        try:
            value = await run_output_stages(pending_terminal_stages(), value)
        except PresetOutputError as exc:
            raise _OutputStageRefused(exc.preset, str(exc)) from exc
        if door_check is not None:
            await door_check(value)

    return check


def drive_result_check(
    result_check: ResultCheck | None, *, receives_outcome: bool, delivery: DeliveryAddress | None
) -> ResultCheck | None:
    """The door's check a drive of a park applies to the run's terminal.

    With a live receiver it is the receiver's ``result_check``; receiver-less, the run's terminal is
    delivered to ``delivery``, so it is the check that address declares (:func:`completion_check_for`),
    and a ``result_check`` given to a receiver-less drive raises ``ValueError``. ``None`` when there
    is no check to apply.
    """
    if result_check is not None and not receives_outcome:
        raise ValueError("a receiver-less drive applies its delivery address's check, never a given result_check")
    return result_check if receives_outcome else completion_check_for(delivery)


async def apply_result_check(result_check: ResultCheck | None, result: Any) -> None:
    """Apply ``result_check`` to ``result``; a refusal raises the run's failed terminal.

    The refusal is a :class:`~tai42_contract.interactions.RunTerminalFailed` carrying
    :func:`~tai42_contract.tools.result_refused_outcome` of the check's reason, or, when an output
    stage of the check (:func:`terminal_result_check`) refused, the stage's
    :func:`~tai42_contract.presets.preset_output_failed_outcome`. ``None`` checks nothing.
    """
    if result_check is None:
        return
    try:
        await result_check(result)
    except _OutputStageRefused as exc:
        raise RunTerminalFailed(preset_output_failed_outcome(exc.preset, exc.reason)) from exc
    except ResultRefused as exc:
        raise RunTerminalFailed(result_refused_outcome(exc.reason)) from exc
