"""The view of the jq library a door's contract is evaluated in."""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING

from tai42_contract.interactions.door_contract import ParkableDoorMixin

from tai42_kit.utils.data.jq_library_provider import bound_view

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

__all__ = ["door_contract_view"]


def door_contract_view(contract: ParkableDoorMixin | None, owner: str | None) -> AbstractAsyncContextManager[None]:
    """Bind ``owner``'s view of the jq library around the evaluation of ``contract``, whose programs are ``owner``'s.

    A contract that carries no program asks for no library: one that does not build fails only the runs of a program.
    """
    carries_program = any(getattr(contract, field, None) is not None for field in ParkableDoorMixin.model_fields)
    return bound_view(owner) if carries_program else nullcontext()
