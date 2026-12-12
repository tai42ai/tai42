"""The tool-target async-park leg riding the conversation door's own park-completion
binding: the parking tool-target and its stored resume continuation that delivers the
deferred outcome back into the conversation. Registers at import via ``@tai42_app.tools.tool``."""

from __future__ import annotations

import json
import os
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.tools import TOOL_META_PAUSES

from tai42_e2e_fixtures.tools.ask_results import parked, resumed_with
from tai42_e2e_fixtures.tools.basic import _E2eProbeRedisSettings
from tai42_e2e_fixtures.tools.driving import driving_as
from tai42_e2e_fixtures.tools.park import _on_expiry_policy

# The tool-target async-park leg (the unified park-completion binding). Unlike the consumer-driver
# and agent probes above, THIS pair rides the CONVERSATION door's OWN park-completion binding:
# ``_run_tool_turn`` binds the generic ``deliver_tool_completion`` continuation (carrying the
# turn's thread as the opaque delivery address AND the originating route name) around a tool
# dispatch, so a tool that async-parks captures that binding and its resumer fires it to deliver
# the deferred outcome back into the conversation. ``e2e_tool_target_park`` is the parking
# tool-target; ``e2e_tool_target_deliver`` is its stored resume continuation, fired once out of
# band on whichever worker resolves the park. Generic: no consumer/engine state, only the opaque
# park-completion binding the door produced and the parked interaction id.

# Far enough out that a driven answer always resolves the park first — an expiry leg forces the
# deadline past explicitly rather than waiting on this window.
_TOOL_TARGET_PARK_EXPIRY_SECONDS = 3600.0

# A sentinel answer the resume continuation reads as a NON-SUCCESS terminal (an aborted/failed
# resume): it RAISES the typed run failure so the ladder drives ``deliver_tool_completion`` with the
# FAILED status and the uniform client-safe notice is delivered — the non-success arm, without
# waiting on the expiry reaper.
_TOOL_TARGET_ABORT_ANSWER = "__abort__"

# A sentinel answer the resume continuation reads as a NON-SUCCESS terminal that carries its own
# participant-facing reply: it RAISES the typed run failure with ``reply`` set to
# ``_TOOL_TARGET_ABORT_REPLY``, so the ladder delivers that text instead of the route's fixed line.
_TOOL_TARGET_ABORT_REPLY_ANSWER = "__abort_reply__"
_TOOL_TARGET_ABORT_REPLY = "That request could not be completed. Please start again."


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_PAUSES: True})
async def e2e_tool_target_park(
    marker: str,
    channel: str | None = None,
    recipient: str | None = None,
    answer_format: str = "text",
    schema: dict[str, Any] | None = None,
    on_expiry: str = "kill",
    on_mismatch: str = "retry",
) -> object:
    """A conversation tool-target that async-parks on ``ask`` and later delivers its
    resumed reply back through the door's generic park-completion binding.

    ``marker`` is the question. ``channel``/``recipient``/``answer_format``/``schema``/``on_expiry``/
    ``on_mismatch`` pass straight to ``ask``, so a route's ``start_expr`` can park the ask on a
    channel (a form to the inbound sender, say), pick its unanswered-park policy (``"kill"``, the
    default, or ``"resume"``) or its unmatched-reply policy (``"retry"``, the default, or
    ``"bridge"``); left unset the ask is an inbox-only text question killed on expiry.

    Runs as the target of a ``target_kind=tool`` conversation route. The conversation door binds a
    delivery address naming ``deliver_tool_completion``, the turn's thread and its opaque
    ``{route_name, message_id}`` context around this dispatch, so ``ask(mode="async")`` captures
    that address as the park's stored delivery address; this tool binds its OWN resume
    continuation (``e2e_tool_target_deliver``) and parks — returning the ``SuspendedInteraction``
    the tool seam keeps by type, so the turn ends SILENTLY (no synchronous reply). The turn
    already runs under the route's bound execution identity, so the park stores THAT as its
    continuation identity and the resume rebinds as it — the tool binds no identity of its own.

    It verifies the door wired the binding (fail loud rather than park with no path back) and
    RPUSHes the parked interaction id onto ``e2e:rec:tool_target_park:{marker}`` (so a spec that
    minted ``marker`` reads back which interaction this turn parked on, and that the turn ran to
    the park at all — the silent turn's completion barrier)."""
    return await _park_on_ask(
        marker,
        channel=channel,
        recipient=recipient,
        answer_format=answer_format,
        schema=schema,
        on_expiry=on_expiry,
        on_mismatch=on_mismatch,
    )


@tai42_app.tools.tool(tags={"e2e"}, meta={TOOL_META_PAUSES: True})
async def e2e_tool_target_hold_and_park(marker: str, state: str, program: str) -> object:
    """Hold a ``program`` write on ``state`` for the turn's reply, then park as ``e2e_tool_target_park`` does.

    The write hands ``program`` the input ``{"label": "asked"}`` on the turn's thread subject; it is
    held in one committed unit until the turn's reply reaches its first announced delivery status,
    which then joins the input as ``status``. The turn lands with its reply pending, so the held
    write waits for the reply the answer's resume sends.
    """
    from tai42_contract.states.models import StateBatchWrite, StateSubject, WriteOrigin
    from tai42_kit.utils.state_context import current_state_context

    context = current_state_context()
    if context is None or context.turn_id is None or "thread" not in context.candidates.by_kind:
        raise RuntimeError("e2e_tool_target_hold_and_park ran outside a conversation turn on a thread")
    candidates = context.candidates
    subject = StateSubject(
        target_kind=candidates.target_kind,
        target_name=candidates.target_name,
        kind="thread",
        key=candidates.by_kind["thread"],
    )
    write = StateBatchWrite(
        state=state, subject=subject, template_jq=program, input={"label": "asked"}, origin=WriteOrigin(consumer="e2e")
    )
    async with tai42_app.states.open_unit() as unit:
        await unit.stage([], on_outcome=[write])
        await unit.commit()
    return await _park_on_ask(marker)


async def _park_on_ask(
    marker: str,
    *,
    channel: str | None = None,
    recipient: str | None = None,
    answer_format: str = "text",
    schema: dict[str, Any] | None = None,
    on_expiry: str = "kill",
    on_mismatch: str = "retry",
) -> object:
    """Park on ``ask`` with ``e2e_tool_target_deliver`` as the resume continuation; record the park under ``marker``."""
    from collections.abc import Awaitable
    from datetime import UTC, datetime, timedelta
    from typing import cast

    from tai42_contract.interactions import AnswerMismatchPolicy, get_park_completion
    from tai42_kit.clients import client_ctx
    from tai42_kit.clients.impl.redis import RedisClient
    from tai42_skeleton.interactions import ask

    # The door binds its delivery address around this dispatch; ``ask`` captures it as the park's
    # stored delivery address. An address without the tool, the thread or the originating route
    # means the door wired none — fail loud rather than park with no path back.
    address = get_park_completion()
    if address.tool is None or address.thread_id is None or "route_name" not in (address.context or {}):
        raise RuntimeError("the tool-target park ran with no park-completion binding from the conversation door")

    with driving_as(continuation="e2e_tool_target_deliver"):
        expiry_at = datetime.now(UTC) + timedelta(seconds=_TOOL_TARGET_PARK_EXPIRY_SECONDS)
        suspended = parked(
            await ask(
                marker,
                mode="async",
                expiry_at=expiry_at,
                channel=channel,
                recipient=recipient,
                answer_format=answer_format,
                schema=schema,
                on_expiry=_on_expiry_policy(on_expiry),
                on_mismatch=AnswerMismatchPolicy(on_mismatch),
            )
        )

    park_record = json.dumps({"interaction_id": suspended.interaction_id, "pid": os.getpid()})
    async with client_ctx(RedisClient, _E2eProbeRedisSettings()) as client:
        await cast(Awaitable[int], client.rpush(f"e2e:rec:tool_target_park:{marker}", park_record))
    return suspended


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_tool_target_deliver(interaction_id: str, ask_result: Any) -> dict:
    """The stored resume continuation the tool-target park fires ONCE out of band.

    The platform's continuation seam fires it with ``{interaction_id, ask_result}``
    under the park's stored (route execution-key) identity, on whichever worker resolves the park. It RETURNS the
    resumed run's TERMINAL; the platform's delivery ladder then fires the door's bound
    ``deliver_tool_completion`` under its own delivery-fire context and maps the terminal through
    the ORIGINATING route's ``reply_expr`` — an address tool delivers ONLY inside that fire, never
    from a raw resumer call:

    * a genuine answer is a clean-success terminal — a RETURN of ``{"result": {"answer": answer}}``,
      which is always a success, so the ladder delivers it ``succeeded`` mapped through ``reply_expr``;
    * the generic expiry marker OR the abort sentinel is a NON-SUCCESS terminal — the continuation
      RAISES the typed run failure — so the ladder delivers ``failed`` and the route's uniform
      client-safe notice is sent (never a mapped reply, never silence);
    * the abort-with-reply sentinel is a NON-SUCCESS terminal whose typed run failure carries a
      participant-facing ``reply``, so the ladder delivers ``failed`` and that reply is sent in
      place of the route's notice.

    RPUSHes ``{status, answer, reply_to, params, pid}`` onto
    ``e2e:rec:tool_target_deliver:{interaction_id}`` so a spec reads that the resume fired, through
    which terminal, and what the answer, its quoted message and its params were; the platform keys delivery on the run's
    completion id, so a redelivery of the same terminal lands once."""
    from collections.abc import Awaitable
    from typing import cast

    from tai42_contract.interactions import (
        EXPIRY_ANSWER,
        PARK_COMPLETION_FAILED,
        PARK_COMPLETION_SUCCEEDED,
        RunTerminalFailed,
    )
    from tai42_kit.clients import client_ctx
    from tai42_kit.clients.impl.redis import RedisClient

    resumed = resumed_with(ask_result)
    answer = resumed.answer
    non_success = answer in (EXPIRY_ANSWER, _TOOL_TARGET_ABORT_ANSWER, _TOOL_TARGET_ABORT_REPLY_ANSWER)
    status = PARK_COMPLETION_FAILED if non_success else PARK_COMPLETION_SUCCEEDED
    record = json.dumps(
        {
            "status": status,
            "answer": answer,
            "reply_to": None if resumed.reply_to is None else resumed.reply_to.model_dump(mode="json"),
            "params": resumed.params,
            "pid": os.getpid(),
        }
    )
    async with client_ctx(RedisClient, _E2eProbeRedisSettings()) as client:
        await cast(Awaitable[int], client.rpush(f"e2e:rec:tool_target_deliver:{interaction_id}", record))

    if non_success:
        # A FAILED terminal is signalled by RAISING the typed run failure — a return is always a
        # success. The delivery ladder catches it, fires ``deliver_tool_completion`` with the FAILED
        # status, and the route (carrying no error mapping) delivers its uniform client-safe notice,
        # or the failure's own reply when it carries one.
        reply = _TOOL_TARGET_ABORT_REPLY if answer == _TOOL_TARGET_ABORT_REPLY_ANSWER else None
        raise RunTerminalFailed({"reason": "aborted"}, reply=reply)
    # A clean success: no failure status, shaped so the route's ``reply_expr`` (``.result.answer``)
    # maps it.
    return {"result": {"answer": answer}}
