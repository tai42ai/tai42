"""The variables' operations: the read of those in the caller's reach, the create, and the owner's acts.

A secret's value enters by the create and the replace, and no operation answers it.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.ownership import OwnerEndedError, OwnershipAct, OwnerUnboundError, RecordOutOfReachError
from tai42_contract.secrets import SecretText
from tai42_contract.variables import VARIABLE_KIND, Variable, VariableView, lawful_variable_name

from tai42_skeleton.access_control.management import principal_display_names, shown_principal_name
from tai42_skeleton.connectors.oauth.crypto import encrypt
from tai42_skeleton.operations.connector_store_gate import connector_store_refusals
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    USE_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.response_models.variables import VariableDeleted, VariableListView
from tai42_skeleton.ownership.check import check_act, records_in_reach
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.ownership.standing import owned_create
from tai42_skeleton.variables import store
from tai42_skeleton.variables.ownership import rewrite_variable_ownership, stored_variable
from tai42_skeleton.variables.store import StoredVariable


class VariableCreate(BaseModel):
    """The create's body."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="The name code reads the variable by. It never changes.")
    value: str = Field(description="The variable's text, kept as given.")
    secret: bool = Field(default=False, description="Whether the value is kept encrypted and never answered.")


class VariableReplace(BaseModel):
    """The replace's body."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(description="The text that replaces the variable's value, kept as given.")


def _view(stored: StoredVariable, owner_name: str) -> VariableView:
    variable = stored.record
    return VariableView.model_validate(
        {
            **variable.model_dump(),
            "has_value": not variable.secret or stored.sealed_value is not None,
            "owner_display_name": owner_name,
        }
    )


async def _view_of_one(stored: StoredVariable) -> VariableView:
    return _view(stored, await shown_principal_name(stored.record.owner))


def _valued(variable: Variable, value: str) -> StoredVariable:
    """``variable`` holding ``value``: in its record where it is plain, sealed beside it where it is secret."""
    if not variable.secret:
        return StoredVariable(variable.model_copy(update={"value": value}), None)
    with connector_store_refusals():
        return StoredVariable(variable, encrypt(value.encode(), aad=variable.name))


@operation(summary="List the variables", tags=["variables"], response_model=VariableListView)
async def list_variables() -> VariableListView:
    """List the variables in the caller's reach, in name order; a secret's ``value`` is null."""
    if not store.variable_store_configured():
        return VariableListView(items=[])
    reached = await records_in_reach([(stored, stored.record) for stored in await store.read_every_variable()])
    if not reached:
        return VariableListView(items=[])
    names = await principal_display_names()
    return VariableListView(
        items=[_view(stored, names.get(variable.owner, variable.owner)) for stored, variable in reached]
    )


@operation(
    summary="Read a variable",
    tags=["variables"],
    errors=[NotSupportedError, *USE_ERRORS],
    response_model=VariableView,
)
async def get_variable(name: str) -> VariableView:
    """Read the variable ``name``; a secret's ``value`` is null."""
    stored = (await store.read_variables((name,))).get(name)
    if stored is None:
        raise RecordOutOfReachError(VARIABLE_KIND, name)
    await check_act(stored.record, OwnershipAct.READ, name=name)
    return await _view_of_one(stored)


@operation(
    summary="Create a variable",
    tags=["variables"],
    errors=[BadRequestError, ConflictError, NotSupportedError, OwnerEndedError, OwnerUnboundError],
    request_model=VariableCreate,
    response_model=VariableView,
)
async def create_variable(name: str, value: SecretText, secret: bool = False) -> VariableView:
    """Create the variable ``name``, owned by the acting principal and private; ``secret`` is set here for good."""
    try:
        lawful_variable_name(name)
    except ValueError as exc:
        raise BadRequestError(str(exc), extra={"field": "name"}) from exc
    async with owned_create(VARIABLE_KIND) as owner:
        now = datetime.now(UTC)
        variable = Variable(
            name=name, value=None if secret else value, secret=secret, owner=owner, created_at=now, updated_at=now
        )
        stored = _valued(variable, value)
        if not await store.create_variable(stored):
            raise ConflictError(f"variable {name} already exists", extra={"field": "name"})
    return await _view_of_one(stored)


@operation(
    summary="Replace a variable's value",
    tags=["variables"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=VariableReplace,
    response_model=VariableView,
)
async def replace_variable(name: str, value: SecretText) -> VariableView:
    """Replace the value of the variable ``name``, its owner's act; a plain one stays plain and a secret one secret."""
    async with owners_write(VARIABLE_KIND, name, OwnershipAct.EDIT, read=lambda: stored_variable(name)) as variable:
        stored = _valued(variable.model_copy(update={"updated_at": datetime.now(UTC)}), value)
        if not await store.write_variable_value(stored):
            raise RecordOutOfReachError(VARIABLE_KIND, name)
    return await _view_of_one(stored)


@operation(
    summary="Delete a variable",
    tags=["variables"],
    destructive=True,
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=VariableDeleted,
)
async def delete_variable(name: str) -> VariableDeleted:
    """Delete the variable ``name``, its owner's act; code that reads it fails at its next call."""
    async with owners_write(VARIABLE_KIND, name, OwnershipAct.DELETE, read=lambda: stored_variable(name)):
        if not await store.delete_variable(name):
            raise RecordOutOfReachError(VARIABLE_KIND, name)
    return VariableDeleted(name=name)


async def _share(name: str, share_with: ShareWith | None) -> SharedRecordView:
    return await share_record(
        VARIABLE_KIND,
        name,
        share_with,
        read=lambda: stored_variable(name),
        write=rewrite_variable_ownership,
    )


@operation(
    summary="Share a variable",
    tags=["variables"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_variable(name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the variable ``name`` with the principals named, or with ``*``, its owner's act."""
    return await _share(name, share_with)


@operation(
    summary="Unshare a variable",
    tags=["variables"],
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_variable(name: str) -> SharedRecordView:
    """Return the variable ``name`` to private, its owner's act."""
    return await _share(name, None)


__all__ = [
    "create_variable",
    "delete_variable",
    "get_variable",
    "list_variables",
    "replace_variable",
    "share_variable",
    "unshare_variable",
]
