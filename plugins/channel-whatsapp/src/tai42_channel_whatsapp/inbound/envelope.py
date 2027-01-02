"""Webhook payload traversal: the ``entry[].changes[]`` values a POST batches."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)


class WebhookValue(NamedTuple):
    """One change's ``value``, with the webhook ``field`` it is of and its entry's id (``account_id``)."""

    account_id: str | None
    field: str | None
    value: dict[str, Any]


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def iter_values(payload: Any) -> Iterator[WebhookValue]:
    """Every ``entry[].changes[]`` whose ``value`` is an object in a webhook payload.

    A webhook batches: multiple entries, changes, messages and statuses in one
    POST. Non-object ``entry``/``change`` items are skipped so a well-signed but
    odd payload never crashes the door.
    """
    if not isinstance(payload, dict):
        return
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return
    for entry_index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            logger.warning("whatsapp entry[%d] is not an object but %s; skipping", entry_index, type(entry).__name__)
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        account_id = _text(entry.get("id"))
        for change_index, change in enumerate(changes):
            if not isinstance(change, dict):
                logger.warning(
                    "whatsapp changes[%d] of the account %s is not an object but %s; skipping",
                    change_index,
                    account_id,
                    type(change).__name__,
                )
                continue
            value = change.get("value")
            if isinstance(value, dict):
                yield WebhookValue(account_id, _text(change.get("field")), value)


def as_list(value: Any) -> list[Any]:
    """The value if it is a JSON array, else an empty list."""
    return value if isinstance(value, list) else []
