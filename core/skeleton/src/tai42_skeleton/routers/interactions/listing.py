"""Paged pending-list and parked-interactions audit door adapters for the interactions surface."""

from __future__ import annotations

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door

from tai42_skeleton.operations import operation_metadata_of, register_operation_route
from tai42_skeleton.operations.adapter import read_page_window, read_query_int
from tai42_skeleton.operations.interactions import list_interactions as _list_interactions_op
from tai42_skeleton.operations.interactions import list_pending_interactions as _list_pending_interactions_op
from tai42_skeleton.routers.interactions.family_door import API_INTERACTIONS_DOOR

register_door(API_INTERACTIONS_DOOR)


async def _extract_page_window(request: Request) -> dict:
    """The ``?cursor=`` / ``?page_size=`` window as the list door's flat arguments.

    A GET reads its parameters from the query string, never a body. A non-integer page size
    is a loud 400 here; the operation unpacks the cursor, range-checks the size and caps it.
    """
    return read_page_window(request)


list_interactions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_interactions_op),
    door=API_INTERACTIONS_DOOR.name,
    path="/api/interactions",
    method="GET",
    context_extractor=_extract_page_window,
    action="read",
)


async def _extract_pending_limit(request: Request) -> dict:
    """The ``?limit=`` slice as the audit door's flat argument.

    A GET reads its parameters from the query string, never a body. A non-integer
    is a loud 400 here; the operation clamps the value into range.
    """
    limit = read_query_int(request, "limit")
    return {} if limit is None else {"limit": limit}


list_pending_interactions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_pending_interactions_op),
    door=API_INTERACTIONS_DOOR.name,
    path="/api/interactions/pending",
    method="GET",
    context_extractor=_extract_pending_limit,
    action="read",
)
