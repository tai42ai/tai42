"""Resources HTTP surface — ``/api/resources/*`` (AUTHED).

An AUTHED thin adapter over the operation in ``tai42_skeleton.operations.resources``.
The single ``get_resource_by_id`` operation backs both methods of ``/api/resources/get``:

- ``GET /api/resources/get?resource_id=...`` — the plain fetch-as-is door. It reads
  ``resource_id`` from the query string, never renders (no ``kwargs``), and is
  ``action="read"``, so a role with the ``resources`` READ level can fetch a stored
  resource.
- ``POST /api/resources/get`` — the render door. Its ``kwargs`` is arbitrary
  nested JSON that legitimately needs a request body, so it is a write-classed POST;
  the READ level does not open it.

Both methods are registered over the SAME operation. The GET is registered FIRST so the
shared operation metadata's ``http_method`` settles on the POST (the render door) for
the projected MCP tool's tool-edge authorization.

Success bodies are ``{"data": ...}`` (a text string or a media wire block); failures
are ``{"error": "<message>"}``. A missing resource is a ``404``; a traversal-escaping
id, a render of media, or broken Jinja is a ``400``. Both methods only READ — they
never mutate the store, so the operation is not destructive.
"""

from __future__ import annotations

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import register_operation_route
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.resources import ResourceGetQuery
from tai42_skeleton.operations.resources import get_resource_by_id as _get_resource_by_id_op

#: The resources family's door.
API_RESOURCES_DOOR = DoorDeclaration(
    name="api:resources",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner=__name__,
)
register_door(API_RESOURCES_DOOR)


async def _extract_get_query(request: Request) -> dict:
    """Read the required ``resource_id`` from the query into the operation's flat argument.

    Rejects an absent or empty id with the explicit 400 (never a GET body).
    """
    resource_id = request.query_params.get("resource_id")
    if not resource_id:
        raise BadRequestError("query param 'resource_id' is required")
    return {"resource_id": resource_id}


# The plain fetch-as-is door: ``GET /api/resources/get?resource_id=...``. The extractor
# reads the flat ``resource_id`` from the query string (a GET never reads a body), so the
# resource is returned as-is; the published query is ``ResourceGetQuery`` (``resource_id``
# alone — ``kwargs`` is a body input the render POST takes). Registered BEFORE the
# POST so the shared operation metadata's ``http_method`` ends on the POST.
fetch_resource = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_resource_by_id_op),
    door=API_RESOURCES_DOOR.name,
    path="/api/resources/get",
    method="GET",
    context_extractor=_extract_get_query,
    request_model=ResourceGetQuery,
    action="read",
)

# The render door: ``POST /api/resources/get``. Its ``kwargs`` is arbitrary
# nested JSON that needs a request body, so it is a write-classed POST.
get_resource_by_id = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_resource_by_id_op),
    door=API_RESOURCES_DOOR.name,
    path="/api/resources/get",
    method="POST",
    action="write",
)
