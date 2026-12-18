"""Per-thread control-mode doors: read the mode in force for a thread and set a per-thread override.

The read also reports where the mode comes from.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.conversations import CONVERSATION_MODES

from tai42_skeleton.operations import BadRequestError, NotFoundError, operation
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.conversations import ThreadModeSetResult, ThreadModeView

from .backend import _require_backend, _require_route
from .models import ThreadModeSet
from .routes import _route_in_reach, _validate_route_name
from .threads_delete import _thread_delete_routes


@operation(
    summary="Read a conversation thread's control mode",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, *USE_ERRORS],
    response_model=ThreadModeView,
)
async def get_conversation_thread_mode(route_name: str, thread_id: str) -> dict[str, Any]:
    """The mode in force for ``thread_id`` on ``route_name`` and where it comes from.

    Returns ``{"mode", "source"}``, ``source`` being ``thread`` for a per-thread override and
    ``route`` for the no-override default. A route-keyed thread's default is the route's
    ``initial_mode``; a LINKED person's aggregated thread defaults to ``manual`` when ANY
    route the person spans defaults to ``manual``, else ``agent``.

    The mode is read by the route's readers, decided by the one check as the route's own read
    is: anyone else, the route unknown or not, meets the one 404, and a sharee reading a
    disabled route its 409. The thread-belongs-to-route guard is the thread delete's: a
    route-keyed id off the route is a 400, a person thread off the named route a 404. A blank
    ``thread_id`` is a 400.
    """
    _validate_route_name(route_name)
    if not thread_id.strip():
        raise BadRequestError("thread_id must be a non-blank thread identifier")
    manager = _require_backend()
    await _route_in_reach(route_name)
    route_names = await _thread_delete_routes(thread_id, route_name)
    override = await manager.modes.get_mode(thread_id)
    if override is not None:
        return {"mode": override, "source": "thread"}
    from tai42_skeleton.conversations.mode import default_mode_for_routes

    return {"mode": await default_mode_for_routes(manager, route_names), "source": "route"}


@operation(
    summary="Set a conversation thread's control mode",
    tags=["conversations"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    request_model=ThreadModeSet,
    response_model=ThreadModeSetResult,
)
async def set_conversation_thread_mode(route_name: str, thread_id: str, mode: str) -> dict[str, Any]:
    """Set the per-thread mode override for ``thread_id`` on ``route_name`` to ``mode``.

    ``mode`` is one of ``agent``/``manual``. Returns ``{"route_name", "thread_id", "mode",
    "source"}`` with ``source`` always ``thread`` — a set writes an override.

    This is the one way a thread's mode is set: the caller names the thread.

    Caller authority is the door's grantable ``write`` action. The thread-belongs-to-route
    guard is the thread delete's: a route-keyed id off the route is a 400, a person thread off
    the named route a 404. An unknown route is a loud 404; a blank ``thread_id`` or a ``mode``
    outside the vocabulary is a 400.
    """
    _validate_route_name(route_name)
    if not thread_id.strip():
        raise BadRequestError("thread_id must be a non-blank thread identifier")
    if mode not in CONVERSATION_MODES:
        raise BadRequestError(f"mode must be one of {list(CONVERSATION_MODES)}: {mode!r}")
    manager = _require_backend()
    await _require_route(manager, route_name)
    await _thread_delete_routes(thread_id, route_name)
    stored = await manager.modes.set_mode(thread_id, mode)
    return {"route_name": route_name, "thread_id": thread_id, "mode": stored, "source": "thread"}
