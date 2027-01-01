"""The turn engine — turns an accepted message into a tool turn or a session's input.

One inbound message (channel door :func:`accept`, a channel's reaction door
:func:`accept_reaction`, authed API door :func:`submit_api_message`, event door
:func:`submit_event`) resolves to its route and runs that route's target under the route's
runs_as key: a TOOL target IN-PROCESS, its produced answer persisted as a durable record the
delivery executor sends back; an AGENT template or a SESSION target as an input of a session,
whose holder answers the address.

A parked tool target resumes out of band and its resuming consumer owns delivery-back, so the
platform binds a generic tool-route completion and ends the turn silently.

This package re-exports the public turn API; the concern submodules hold the doors, the
target runs, the pairing turn, scheduling and the resumed-answer delivery tool.
"""

from __future__ import annotations

from tai42_skeleton.conversations.turn.api_door import submit_api_message
from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult
from tai42_skeleton.conversations.turn.completion_delivery import (
    DELIVER_TOOL_COMPLETION_NAME,
    deliver_tool_completion,
)
from tai42_skeleton.conversations.turn.errors import (
    CompletionDeliveryError,
    ConversationRouteResolutionError,
    ThreadAddressUnknownError,
    ThreadNotFoundError,
    UnauthenticatedApiCallerError,
)
from tai42_skeleton.conversations.turn.event_door import accept_reaction, submit_event
from tai42_skeleton.conversations.turn.intake import accept
from tai42_skeleton.conversations.turn.operator_send import operator_send
from tai42_skeleton.conversations.turn.redrive import redrive_accepted

# Re-exported (not part of the public API) so the command classifier's ``mint_pairing_code``
# can read it through this package at call time, breaking the turn<->pairing import cycle
# while staying patchable at the ``conversations.turn`` alias.
from tai42_skeleton.conversations.turn.routing import _resolve_channel_route  # noqa: F401

__all__ = [
    "DELIVER_TOOL_COMPLETION_NAME",
    "ApiSubmitResult",
    "CompletionDeliveryError",
    "ConversationRouteResolutionError",
    "ThreadAddressUnknownError",
    "ThreadNotFoundError",
    "UnauthenticatedApiCallerError",
    "accept",
    "accept_reaction",
    "deliver_tool_completion",
    "operator_send",
    "redrive_accepted",
    "submit_api_message",
    "submit_event",
]
