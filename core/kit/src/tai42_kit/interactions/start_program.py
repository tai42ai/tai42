"""A start program, the step that builds a session's whole input, on every door that runs one: its run, its failure."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from tai42_kit.interactions.door_contract import DOOR_EXPRESSION_FAILURES, evaluate_door_contract

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tai42_contract.interactions.door_contract import ParkableDoorMixin

    from tai42_kit.interactions.door_contract import DoorContractOutcome


class StartProgramError(Exception):
    """A start program failed, or built an input the session does not take."""


@contextmanager
def raised_as_start_program_error() -> Iterator[None]:
    """Raise a failure of a program itself (:data:`DOOR_EXPRESSION_FAILURES`) as :class:`StartProgramError`."""
    try:
        yield
    except DOOR_EXPRESSION_FAILURES as exc:
        raise StartProgramError(f"start_expr error: {exc}") from exc


async def evaluate_start_program(
    contract: ParkableDoorMixin, document: Any, parked: list[dict[str, Any]]
) -> DoorContractOutcome:
    """``contract``'s programs evaluated over ``document`` with ``parked`` bound (:func:`evaluate_door_contract`).

    A failure of a program itself (:data:`DOOR_EXPRESSION_FAILURES`) raises :class:`StartProgramError`; every other
    failure (the store, the network) propagates as itself.
    """
    with raised_as_start_program_error():
        return await evaluate_door_contract(contract, document, parked)


__all__ = ["StartProgramError", "evaluate_start_program", "raised_as_start_program_error"]
