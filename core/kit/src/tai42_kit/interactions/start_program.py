"""A start program, the step that builds a session's whole input, on every door that runs one: its run, its failure."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tai42_contract.interactions.door_contract import DoorContractError
from tai42_contract.template import TemplateRenderError

from tai42_kit.interactions.door_contract import evaluate_door_contract
from tai42_kit.utils.data import JqProgramError

if TYPE_CHECKING:
    from tai42_contract.interactions.door_contract import ParkableDoorMixin

    from tai42_kit.interactions.door_contract import DoorContractOutcome


class StartProgramError(Exception):
    """A start program failed, or built an input the session does not take."""


async def evaluate_start_program(
    contract: ParkableDoorMixin, document: Any, parked: list[dict[str, Any]]
) -> DoorContractOutcome:
    """``contract``'s programs evaluated over ``document`` with ``parked`` bound (:func:`evaluate_door_contract`).

    A failure of a program itself (a text that cannot be rendered as authored, a jq that fails, a result of another
    shape) raises :class:`StartProgramError`; every other failure (the store, the network) propagates as itself.
    """
    try:
        return await evaluate_door_contract(contract, document, parked)
    except (TemplateRenderError, JqProgramError, DoorContractError) as exc:
        raise StartProgramError(f"start_expr error: {exc}") from exc


__all__ = ["StartProgramError", "evaluate_start_program"]
