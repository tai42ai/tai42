"""The endpoint-driven form sidecar: an :class:`EndpointForm` kept under its ask's ``interaction_id``.

An endpoint-driven Flow's data-endpoint request carries only the ``flow_token`` (the interaction
id), so the data endpoint reads the form's layout, reactions and the caller's sentences from this
sidecar for as long as the ask's answer budget lasts.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tai42_kit.conversations.pending_reply import seconds_until

from tai42_channel_whatsapp.flows_endpoint import FORM_LINE_MEMBERS
from tai42_channel_whatsapp.redis_connection import whatsapp_redis

logger = logging.getLogger(__name__)


def _endpoint_form_key(interaction_id: str) -> str:
    return f"channel:whatsapp:endpoint-form:{interaction_id}"


@dataclass(frozen=True)
class EndpointForm:
    """What the data endpoint reads of an endpoint-driven form ask, keyed by its ``interaction_id``.

    ``schema`` and ``pages`` lay out its steps; ``reactions`` (the :class:`FormReactions` dump, or
    ``None``) names the consumer reactions to run after a clean shape check; ``option_fields`` the
    fields whose per-send option list replaced their schema enum; ``invalid`` and ``required`` the
    caller's per-field ``wording.form.fields[<name>].invalid`` / ``.required`` sentences; ``lines``
    the caller's form-level lines the endpoint draws, keyed by a member of
    :data:`~tai42_channel_whatsapp.flows_endpoint.FORM_LINE_MEMBERS`.
    """

    schema: dict[str, Any]
    pages: list[dict[str, Any]] | None
    reactions: dict[str, Any] | None
    option_fields: list[str]
    invalid: dict[str, str]
    required: dict[str, str]
    lines: dict[str, str]


async def cache_endpoint_form(interaction_id: str, form: EndpointForm, timeout_at: datetime) -> None:
    """Store an endpoint-driven form ask's :class:`EndpointForm` under its ``interaction_id``, for the answer budget.

    An endpoint-driven Flow's data-endpoint request carries only the ``flow_token`` (the interaction
    id), never the schema, so this sidecar is the only place the endpoint can recover the schema
    and pages (to coerce and check a step), the declared reactions (to run after a clean check) and
    the caller's sentences (to word a refused field). Everything a screen carries forward rides the
    request itself. The entry expires with the ask's own deadline, so a stale token resolves to a
    clean miss. A record for a form past its deadline is not written (nothing left to check).
    """
    remaining = seconds_until(timeout_at)
    if remaining <= 0:
        return
    value = json.dumps(
        {
            "schema": form.schema,
            "pages": form.pages,
            "reactions": form.reactions,
            "option_fields": sorted(form.option_fields),
            "invalid": form.invalid,
            "required": form.required,
            "lines": form.lines,
        }
    )
    async with whatsapp_redis() as redis:
        await redis.set(_endpoint_form_key(interaction_id), value, ex=remaining)


async def get_endpoint_form(interaction_id: str) -> EndpointForm | None:
    """Return the :class:`EndpointForm` cached for an endpoint-driven form ask, or ``None`` on a miss.

    A miss means the form's token is unknown or its budget has expired — the data endpoint
    treats it as a no-longer-valid flow token (never a crash on the endpoint path). A stored value
    that is not a complete sidecar is a miss too, logged: the ``invalid``, ``required`` and ``lines``
    maps must each be a string-to-string map, and ``lines`` may key only a form-line member.
    """
    async with whatsapp_redis() as redis:
        raw = await redis.get(_endpoint_form_key(interaction_id))
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("cached endpoint form for %s is not valid JSON; treating as a miss", interaction_id)
        return None
    if (
        not isinstance(parsed, dict)
        or not isinstance(parsed.get("schema"), dict)
        or not isinstance(parsed.get("option_fields"), list)
        or not _is_text_map(parsed.get("invalid"))
        or not _is_text_map(parsed.get("required"))
        or not _is_text_map(parsed.get("lines"))
        or not set(parsed["lines"]) <= set(FORM_LINE_MEMBERS)
    ):
        logger.warning("cached endpoint form for %s is not a complete form sidecar; treating as a miss", interaction_id)
        return None
    return EndpointForm(
        schema=parsed["schema"],
        pages=parsed.get("pages"),
        reactions=parsed.get("reactions"),
        option_fields=parsed["option_fields"],
        invalid=parsed["invalid"],
        required=parsed["required"],
        lines=parsed["lines"],
    )


def _is_text_map(value: Any) -> bool:
    # A sidecar map of the caller's words: string keys to string values.
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


async def drop_endpoint_form(interaction_id: str) -> None:
    """Delete the endpoint-driven form's data-endpoint sidecar (keyed by the id, so it can belong to no other ask).

    Idempotent: a missing sidecar is a no-op.
    """
    async with whatsapp_redis() as redis:
        await redis.delete(_endpoint_form_key(interaction_id))
