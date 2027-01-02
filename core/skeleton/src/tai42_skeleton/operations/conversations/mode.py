"""Per-thread control-mode doors: read the mode in force for a thread and set a per-thread override.

The read also reports where the mode comes from.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.conversations import CONVERSATION_MODES

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.operations.response_models.conversations import ThreadModeSetResult, ThreadModeView

from .backend import _require_backend, _require_route
from .listed_thread import _conversation_of
from .models import ThreadModeQuery, ThreadModeSet
from .routes import _route_in_reach, _validate_route_name


@operation(
    summary="Read a conversation thread's control mode",
    tags=["conversations"],
    errors=[BadRequestError, NotFoundError, NotSupportedError, *USE_ERRORS],
    query_model=ThreadModeQuery,
    response_model=ThreadModeView,
)
async def get_conversation_thread_mode(route_name: str, thread_id: str) -> dict[str, Any]:
    """The mode in force for the conversation ``thread_id`` stands for on ``route_name``, and where it comes from.

    ``thread_id`` is any thread the route lists. A row whose address was linked since reads the person's
    conversation, a person a link absorbed their survivor's, and a person an unlink left one address that
    address's.

    Returns ``{"thread_id", "mode", "source"}``: ``thread_id`` the conversation read, ``source``
    ``thread`` for a per-thread override and ``route`` for the no-override default. A route-keyed
    thread's default is the route's ``initial_mode``; a LINKED person's aggregated thread defaults
    to ``manual`` when ANY route the person spans defaults to ``manual``, else ``agent``.

    The mode is read by the route's readers, decided by the one check as the route's own read
    is: anyone else, the route unknown or not, meets the one 404, and a sharee reading a
    disabled route its 409. A route-keyed id off the route is a 400; a person thread off the named
    route, or whose conversation is on another route, a 404. Over HTTP, a missing or blank
    ``thread_id`` is a 422 naming it; as a tool call, a blank one is a 400.
    """
    _validate_route_name(route_name)
    if not thread_id.strip():
        raise BadRequestError("thread_id must be a non-blank thread identifier")
    manager = _require_backend()
    route = await _route_in_reach(route_name)
    conversation = await _conversation_of(route, thread_id)
    override = await manager.modes.get_mode(conversation.thread_id)
    if override is not None:
        return {"thread_id": conversation.thread_id, "mode": override, "source": "thread"}
    from tai42_skeleton.conversations.mode import default_mode

    default = await default_mode(route, conversation.thread_id)
    return {"thread_id": conversation.thread_id, "mode": default, "source": "route"}


@operation(
    summary="Set a conversation thread's control mode",
    tags=["conversations"],
    destructive=True,
    errors=[BadRequestError, NotFoundError, NotSupportedError],
    request_model=ThreadModeSet,
    response_model=ThreadModeSetResult,
)
async def set_conversation_thread_mode(route_name: str, thread_id: str, mode: str) -> dict[str, Any]:
    """Set the mode override of the conversation ``thread_id`` stands for on ``route_name`` to ``mode``.

    ``thread_id`` is any thread the route lists, resolved as the mode read resolves it.
    ``mode`` is one of ``agent``/``manual``. Returns ``{"route_name", "thread_id", "mode",
    "source"}``: ``thread_id`` the conversation the override was written on, ``source`` always ``thread``.

    This is the one way a thread's mode is set: the caller names the thread.

    Caller authority is the door's grantable ``write`` action. A route-keyed id off the route is a
    400; a person thread off the named route, or whose conversation is on another route, a 404. An
    unknown route is a loud 404; a blank ``thread_id`` or a ``mode``
    outside the vocabulary is a 400.
    """
    _validate_route_name(route_name)
    if not thread_id.strip():
        raise BadRequestError("thread_id must be a non-blank thread identifier")
    if mode not in CONVERSATION_MODES:
        raise BadRequestError(f"mode must be one of {list(CONVERSATION_MODES)}: {mode!r}")
    manager = _require_backend()
    conversation = await _conversation_of(await _require_route(manager, route_name), thread_id)
    stored = await manager.modes.set_mode(conversation.thread_id, mode)
    return {"route_name": route_name, "thread_id": conversation.thread_id, "mode": stored, "source": "thread"}
