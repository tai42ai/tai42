"""The variable kind's ownership: its stored record, its registration."""

from __future__ import annotations

from tai42_contract.ownership import OwnedKindRegistration, RecordOutOfReachError
from tai42_contract.variables import VARIABLE_KIND, Variable
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.variables.store import (
    list_variables,
    read_variables,
    remove_variables_of,
    write_variable_ownership,
)


async def stored_variable(name: str) -> Variable:
    """The variable ``name``; a name no variable stands under is out of reach."""
    stored = (await read_variables((name,))).get(name)
    if stored is None:
        raise RecordOutOfReachError(VARIABLE_KIND, name)
    return stored.record


async def rewrite_variable_ownership(variable: Variable) -> None:
    """Store ``variable``'s ownership fields; a variable that no longer stands is out of reach."""
    if not await write_variable_ownership(variable):
        raise RecordOutOfReachError(VARIABLE_KIND, variable.name)


async def _read_all() -> list[tuple[str, Variable]]:
    return [(variable.name, variable) for variable in await list_variables()]


def variable_registration() -> OwnedKindRegistration:
    """The variable kind's registration with the ownership registry."""
    return whole_store_registration(
        VARIABLE_KIND,
        read_all=_read_all,
        rewrite=lambda _name, _as_read, variable: rewrite_variable_ownership(variable),
        remove_with_owner=remove_variables_of,
        share_route="/api/variables/{name}/share",
    )


__all__ = ["rewrite_variable_ownership", "stored_variable", "variable_registration"]
