"""Reacting-form probe tools: drivers that park a reacting form ask over a delivery channel, and
the reaction handlers those forms run while they are open. Each registers at import via
``@tai42_app.tools.tool`` and exposes an ``e2e_record`` Redis observable or its return value."""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable
from typing import Any, cast

from tai42_contract.app import tai42_app

from tai42_e2e_fixtures.form_reaction_script import SCRIPTED_FORM_REACTION, reaction_answers_key
from tai42_e2e_fixtures.probe_record import open_probe_store, push_probe_record
from tai42_e2e_fixtures.tools.ask_results import parked
from tai42_e2e_fixtures.tools.driving import driving_as

# The prefix the handler writes in front of the picked choice when it re-fills ``label``, so a
# leg reads the reaction's own update back out of the channel's answer.
FORM_REACTION_LABEL_PREFIX = "picked "

# The tier whose pick makes the handler raise, so a leg reads a channel's could-not-update line.
FORM_REACTION_FAILING_TIER = "silver"

# The tier whose pick, and whose submit, the handler answers with a field error on ``tier`` (this
# sentence), so a leg reads a channel's error line for a reaction's field errors.
FORM_REACTION_REFUSED_TIER = "bronze"
FORM_REACTION_REFUSED_SENTENCE = "The e2e reaction refuses this tier"

# The tier whose pick the handler answers by clearing ``label`` (a ``None`` value), so a leg reads
# a channel's emptied control.
FORM_REACTION_CLEARING_TIER = "plain"

# The https source ``e2e_form_image_reaction`` fills the ``chart`` image slot with; a leg answers
# it with a routed image so the load needs no network.
FORM_IMAGE_SLOT_SOURCE = "https://images.e2e.test/slot.png"

# The longest a scripted reaction waits for its answer; the platform's reaction deadline cuts it sooner.
_SCRIPTED_ANSWER_CEILING_SECONDS = 30


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_reacting_form_ask(
    question: str,
    channel: str | None,
    recipient: str | None,
    schema: dict[str, Any],
    reactions: dict[str, Any],
    expiry_seconds: float,
    wording: dict[str, Any] | None = None,
    pages: list[dict[str, Any]] | None = None,
    on_mismatch: str = "retry",
    reaction_tool: str = "e2e_form_reaction",
) -> dict:
    """Park an async form ask over ``channel``, or in the inbox alone, whose open form runs ``reaction_tool``.

    ``wording``, ``pages`` and ``on_mismatch`` are the ask's own, passed as they are. Binds
    ``e2e_async_resume`` as the resume continuation and drives under the caller's own execution
    identity (the door binds it from the calling key), so the reaction handler and the resume both
    run as that key. Returns the parked ``interaction_id``; the answer fires ``e2e_async_resume``,
    which records it under ``async_resume:{interaction_id}``.
    """
    from datetime import UTC, datetime, timedelta

    from tai42_contract.interactions import AnswerMismatchPolicy
    from tai42_skeleton.interactions.helper import ask

    with driving_as(continuation="e2e_async_resume"):
        suspended = parked(
            await ask(
                question,
                answer_format="form",
                schema=schema,
                pages=pages,
                channel=channel,
                recipient=recipient,
                reaction_tool=reaction_tool,
                reactions=reactions,
                wording=wording,
                on_mismatch=AnswerMismatchPolicy(on_mismatch),
                mode="async",
                expiry_at=datetime.now(UTC) + timedelta(seconds=expiry_seconds),
            )
        )
    return {"interaction_id": suspended.interaction_id}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_form_reaction(interaction_id: str, event: dict[str, Any], values: dict[str, Any]) -> dict:
    """The reaction handler of a form parked by ``e2e_reacting_form_ask``.

    RPUSHes ``{"event", "values", "pid"}`` onto ``e2e:rec:form_reaction:{interaction_id}`` so a
    leg reads which event fired with which values filled so far, then answers a ``field_changed``
    of ``tier`` by re-filling ``label`` with :data:`FORM_REACTION_LABEL_PREFIX` and the picked
    tier — except a pick of :data:`FORM_REACTION_FAILING_TIER`, which raises, a pick of
    :data:`FORM_REACTION_REFUSED_TIER`, which answers :data:`FORM_REACTION_REFUSED_SENTENCE` as
    the field's error, and a pick of :data:`FORM_REACTION_CLEARING_TIER`, which clears ``label``.
    A ``submitted`` whose values hold :data:`FORM_REACTION_REFUSED_TIER` gets that same error;
    every other event gets an empty update.
    """

    await push_probe_record(f"form_reaction:{interaction_id}", {"event": event, "values": values, "pid": os.getpid()})
    if event.get("kind") == "field_changed" and event.get("field") == "tier":
        if values.get("tier") == FORM_REACTION_FAILING_TIER:
            raise RuntimeError(f"the e2e reaction refuses the {FORM_REACTION_FAILING_TIER} tier")
        if values.get("tier") == FORM_REACTION_REFUSED_TIER:
            return {"errors": {"tier": FORM_REACTION_REFUSED_SENTENCE}}
        if values.get("tier") == FORM_REACTION_CLEARING_TIER:
            return {"values": {"label": None}}
        return {"values": {"label": f"{FORM_REACTION_LABEL_PREFIX}{values.get('tier', '')}"}}
    if event.get("kind") == "submitted" and values.get("tier") == FORM_REACTION_REFUSED_TIER:
        return {"errors": {"tier": FORM_REACTION_REFUSED_SENTENCE}}
    return {}


@tai42_app.tools.tool(name=SCRIPTED_FORM_REACTION, tags={"e2e"})
async def e2e_scripted_form_reaction(interaction_id: str, event: dict[str, Any], values: dict[str, Any]) -> dict:
    """The reaction handler whose every answer a test leaves for it, before the call or while it is held.

    RPUSHes ``{"event", "values", "pid"}`` onto ``e2e:rec:form_reaction:{interaction_id}``, then takes the oldest
    answer left on :func:`reaction_answers_key`, waiting until one is there: the form update it returns, or ``null``,
    on which it raises.
    """
    await push_probe_record(f"form_reaction:{interaction_id}", {"event": event, "values": values, "pid": os.getpid()})
    async with open_probe_store() as client:
        taken = await cast(
            "Awaitable[list[bytes | str] | None]",
            client.blpop([reaction_answers_key(interaction_id)], timeout=_SCRIPTED_ANSWER_CEILING_SECONDS),
        )
    if taken is None:
        raise TimeoutError(f"no answer was left for a reaction of the form {interaction_id}")
    update = json.loads(taken[1])
    if update is None:
        raise RuntimeError("the scripted reaction raises")
    return update


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_form_image_reaction(interaction_id: str, event: dict[str, Any], values: dict[str, Any]) -> dict:
    """The reaction handler of a form whose pages hold an image slot ``chart`` and a text slot ``total``.

    Answers a ``field_changed`` of ``picture``: ``show`` fills the ``chart`` image slot with
    :data:`FORM_IMAGE_SLOT_SOURCE` and the ``total`` text slot with ``"shown"``; ``clear`` sets
    both slots to ``None``. Every other event gets an empty update.
    """
    if event.get("kind") == "field_changed" and event.get("field") == "picture":
        if values.get("picture") == "show":
            return {"display": {"chart": FORM_IMAGE_SLOT_SOURCE, "total": "shown"}}
        if values.get("picture") == "clear":
            return {"display": {"chart": None, "total": None}}
    return {}
