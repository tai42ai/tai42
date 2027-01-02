"""The owner's share and unshare of a state and of a state template."""

from __future__ import annotations

from tai42_contract.states.ownership import STATE_KIND, STATE_TEMPLATE_KIND

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import (
    OWNER_ACT_ERRORS,
    SharedRecordView,
    ShareRequest,
    ShareWith,
    share_record,
)
from tai42_skeleton.operations.states_door import states_door, states_facet
from tai42_skeleton.states.ownership import rewrite_state_ownership, rewrite_state_template_ownership


async def _share_state(name: str, share_with: ShareWith | None) -> SharedRecordView:
    with states_door():
        return await share_record(
            STATE_KIND,
            name,
            share_with,
            read=lambda: states_facet().ownership_of_state(name),
            write=lambda ownership: rewrite_state_ownership(name, ownership),
        )


async def _share_template(name: str, share_with: ShareWith | None) -> SharedRecordView:
    with states_door():
        return await share_record(
            STATE_TEMPLATE_KIND,
            name,
            share_with,
            read=lambda: states_facet().ownership_of_template(name),
            write=lambda ownership: rewrite_state_template_ownership(name, ownership),
        )


@operation(
    summary="Share a state",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_state(name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the state ``name`` with the principals named, or with ``*``, its owner's act.

    A sharee reads the state and reads and writes its records; its schema and its attachments stay the owner's.
    """
    return await _share_state(name, share_with)


@operation(
    summary="Unshare a state",
    tags=["states"],
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_state(name: str) -> SharedRecordView:
    """Return the state ``name`` to private, its owner's act."""
    return await _share_state(name, None)


@operation(
    summary="Share a state template",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, *OWNER_ACT_ERRORS],
    request_model=ShareRequest,
    response_model=SharedRecordView,
)
async def share_state_template(name: str, share_with: ShareWith) -> SharedRecordView:
    """Share the state template ``name`` with the principals named, or with ``*``, its owner's act.

    A sharee reads the template and attaches it on their own states.
    """
    return await _share_template(name, share_with)


@operation(
    summary="Unshare a state template",
    tags=["states"],
    errors=[NotSupportedError, *OWNER_ACT_ERRORS],
    response_model=SharedRecordView,
)
async def unshare_state_template(name: str) -> SharedRecordView:
    """Return the state template ``name`` to private, its owner's act."""
    return await _share_template(name, None)
