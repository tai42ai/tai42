"""The ask-less form sidecar: each ``(waba_id, schema_hash)`` mapped to what decodes and checks its replies.

An ask-less form notification's reply carries only the schema hash (inside its flow token) and no
reservation, so this sidecar keeps the answer schema itself PLUS the reverse of its schema-key →
completion-payload-key map (each completion-payload key back to its schema key), its pages and
option fields: the map decodes the reply's payload-keyed answers back to schema keys before
coercion, and the data endpoint checks an endpoint-driven notify form's steps with the rest. Each
completion-payload key is the field's human-readable label (its schema ``title``, else the property
key, disambiguated ``_2``, ``_3`` … on a collision).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from tai42_channel_whatsapp.redis_connection import whatsapp_redis

logger = logging.getLogger(__name__)


def _flow_schema_key(waba_id: str, schema_hash: str) -> str:
    return f"channel:whatsapp:flow-schema:{waba_id}:{schema_hash}"


@dataclass(frozen=True)
class CachedFlowForm:
    """An ask-less form's durable sidecar, keyed by ``(waba_id, schema_hash)``.

    ``schema`` and ``names`` (each completion-payload label back to its schema key) decode a reply;
    ``pages``, ``option_fields`` (the per-send option-bearing fields, which fold into the
    schema hash) and ``date_bounds`` (the declared bound keys of each field the Flow names bound
    carriers after, a merged range pair's under its START, whose carriers every request echoes)
    let the data endpoint check an endpoint-driven form's steps.
    """

    schema: dict[str, Any]
    names: dict[str, str]
    pages: list[dict[str, Any]] | None
    option_fields: list[str]
    date_bounds: dict[str, list[str]]


async def cache_flow_form(
    waba_id: str,
    schema_hash: str,
    schema: dict[str, Any],
    names: dict[str, str],
    pages: list[dict[str, Any]] | None,
    option_fields: list[str],
    date_bounds: dict[str, list[str]],
) -> None:
    """Store an ask-less form's sidecar under ``(waba_id, schema_hash)``, with no TTL.

    Beside the published-flow id it renders as. ``names`` maps each completion-payload key
    (the field's human-readable label) back to its schema key, so the notify reply (keyed by
    those payload keys, as Meta relays them) decodes to the schema keys and coerces by type;
    ``pages``, ``option_fields`` and ``date_bounds`` (the declared bound keys of each field the Flow
    names bound carriers after, the carriers a request must echo) are what the data endpoint reads
    to check an endpoint-driven form's steps (each fixed per schema hash, which already keys the published Flow).
    Durability is load-bearing here, not an optimization: an inbound reply carries
    only the schema HASH (inside its flow token), never the schema, so this entry can
    NOT be repopulated from the reply — a miss is permanent for every form already
    sitting in a chat, and degrades each of their replies to raw (uncoerced) values.
    The entry is content-addressed — one value per hash — so the unconditional
    overwrite on every send is idempotent. Everything is stored as one value, so a
    hit yields all of it or the read is a clean miss (no half-populated entry to reason about).
    """
    value = json.dumps(
        {
            "schema": schema,
            "names": names,
            "pages": pages,
            "option_fields": sorted(option_fields),
            "date_bounds": date_bounds,
        }
    )
    async with whatsapp_redis() as redis:
        await redis.set(_flow_schema_key(waba_id, schema_hash), value)


async def get_cached_flow_form(waba_id: str, schema_hash: str) -> CachedFlowForm | None:
    """Return the :class:`CachedFlowForm` cached under ``(waba_id, schema_hash)``, or ``None``.

    A miss means a reply for that schema cannot be decoded/coerced and lands with its raw
    values (see :func:`cache_flow_form`). A stored value that is not a JSON object carrying an
    object ``schema``, an object ``names``, a list (or null) ``pages``, a list ``option_fields`` and
    an object ``date_bounds`` of lists is treated as a miss (never a crash on the webhook path).
    """
    async with whatsapp_redis() as redis:
        raw = await redis.get(_flow_schema_key(waba_id, schema_hash))
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("cached flow form under %s is not valid JSON; treating as a miss", schema_hash)
        return None
    if not isinstance(parsed, dict):
        return None
    schema = parsed.get("schema")
    names = parsed.get("names")
    pages = parsed.get("pages")
    option_fields = parsed.get("option_fields")
    date_bounds = parsed.get("date_bounds")
    if (
        not isinstance(schema, dict)
        or not isinstance(names, dict)
        or not (pages is None or isinstance(pages, list))
        or not isinstance(option_fields, list)
        or not isinstance(date_bounds, dict)
        or not all(isinstance(keys, list) for keys in date_bounds.values())
    ):
        logger.warning("cached flow form under %s is not a complete form sidecar; treating as a miss", schema_hash)
        return None
    return CachedFlowForm(schema=schema, names=names, pages=pages, option_fields=option_fields, date_bounds=date_bounds)
