"""Conversation-route management operations behind the ``/api/conversations*`` doors, the CLI and the MCP tools.

A route binds an inbound door (``api`` or ``channel``) to a target — an ``agent`` run or a
``tool`` dispatch — and the ``runs_as`` key that turn runs AS. A row's ``callback_secret``
is shown ONCE at create and withheld from every read. ``create_conversation_route``
DELEGATES authority, so it carries the ``authority_changing`` tier and binds the key BEFORE
any write.

Every routing operation requires the redis conversations backend and otherwise refuses
with a loud 501 (``NotSupportedError``). This package's ``__init__`` is the public seam:
the door submodules stay internal and the whole surface is reached as
``tai42_skeleton.operations.conversations.<door>``.
"""

from __future__ import annotations

from .mode import get_conversation_thread_mode, set_conversation_thread_mode
from .models import MAX_THREAD_PAGE_SIZE
from .operator_send import send_conversation_thread_message
from .persons import get_conversation_person, set_conversation_person_locale
from .reaction import react_to_message
from .reply_codes import list_conversation_reply_codes
from .routes import (
    create_conversation_route,
    delete_conversation_route,
    get_conversation_message,
    get_conversation_route,
    list_conversation_routes,
    route_registration,
    share_conversation_route,
    unshare_conversation_route,
)
from .target_config import (
    delete_conversation_config,
    get_conversation_config,
    list_conversation_configs,
    set_conversation_config,
)
from .threads_delete import delete_conversation_person, delete_conversation_thread
from .threads_read import (
    get_conversation_thread,
    list_conversation_threads,
    list_failed_conversations,
    search_conversation_messages,
)

__all__ = [
    "MAX_THREAD_PAGE_SIZE",
    "create_conversation_route",
    "delete_conversation_config",
    "delete_conversation_person",
    "delete_conversation_route",
    "delete_conversation_thread",
    "get_conversation_config",
    "get_conversation_message",
    "get_conversation_person",
    "get_conversation_route",
    "get_conversation_thread",
    "get_conversation_thread_mode",
    "list_conversation_configs",
    "list_conversation_reply_codes",
    "list_conversation_routes",
    "list_conversation_threads",
    "list_failed_conversations",
    "react_to_message",
    "route_registration",
    "search_conversation_messages",
    "send_conversation_thread_message",
    "set_conversation_config",
    "set_conversation_person_locale",
    "set_conversation_thread_mode",
    "share_conversation_route",
    "unshare_conversation_route",
]
