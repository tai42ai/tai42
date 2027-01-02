"""The one read of variables for a call: each value in clear, or the refusal of the first that serves none."""

from __future__ import annotations

from collections.abc import Collection

from tai42_contract.ownership import OwnershipAct, RecordDisabledError, RecordOutOfReachError

from tai42_skeleton.access_control.management import principal_display_name
from tai42_skeleton.connectors.oauth.crypto import decrypt
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.ownership.check import check_principal_act
from tai42_skeleton.variables.store import StoredVariable, read_variables


async def _unserved(name: str, stored: StoredVariable | None, owner: str) -> str | None:
    """Why ``name`` serves ``owner`` no value, or ``None`` where it serves one."""
    if stored is None:
        return "does not exist (deleted)"
    try:
        await check_principal_act(owner, stored.record, OwnershipAct.USE, name=name)
    except RecordOutOfReachError:
        return f"not {await principal_display_name(owner)}'s to use"
    except RecordDisabledError:
        return "disabled"
    if stored.record.secret and stored.sealed_value is None:
        return "has no value"
    return None


def _clear_value(name: str, stored: StoredVariable) -> str:
    if stored.sealed_value is not None:
        return decrypt(stored.sealed_value, aad=name).decode("utf-8")
    if stored.record.value is None:
        raise ValueError(f"variable {name} was read with no value")
    return stored.record.value


async def resolve_variables(names: Collection[str], *, owner: str, reader: str) -> dict[str, str]:
    """The value of each of ``names`` in clear, by name, read as a use by ``owner``, whoever acts.

    ``reader`` is the display name of what reads them. The first name that serves ``owner`` no value
    raises :class:`~tai42_skeleton.operations.errors.ConflictError`, ``<reader> cannot read <name>``
    with the reason. No name reads nothing.
    """
    if not names:
        return {}
    stored = await read_variables(names)
    values: dict[str, str] = {}
    for name in names:
        found = stored.get(name)
        reason = await _unserved(name, found, owner)
        if found is None or reason is not None:
            raise ConflictError(f"{reader} cannot read {name}: {reason}")
        values[name] = _clear_value(name, found)
    return values


__all__ = ["resolve_variables"]
