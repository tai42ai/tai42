"""Write a connection's own settings, in the shape its connector's plugin registered."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.connectors.connection_steps import connection_steps
from tai42_skeleton.connectors.providers.registry import ConnectorEntry, usable_connector
from tai42_skeleton.connectors.runtime.locks import connection_lock
from tai42_skeleton.connectors.store.persistence import load_record_with_blob

from .persist import _persist


async def write_settings(*, connection_id: str, settings: dict[str, Any]) -> dict[str, Any]:
    """Store ``settings`` as the connection's own, in place of all it held, and answer what is stored.

    A member left out, or ``None``, is not stored: the installation's value stands for it.
    """
    async with connection_lock(connection_id):
        record, started_blob = await load_record_with_blob(connection_id, durable=True)
        own = _own_settings(await usable_connector(record.connector_id, record.owner), settings)
        await _persist(record.rewritten({"settings": own}), expected_blob=started_blob)
    return own


def _own_settings(entry: ConnectorEntry, settings: dict[str, Any]) -> dict[str, Any]:
    """The members ``settings`` sets, as they are stored; what the connector does not take raises ``ValueError``."""
    steps = connection_steps(entry.descriptor.id)
    if steps.connection_settings is None:
        if settings:
            raise ValueError(f"a {entry.descriptor.noun.one} for {entry.display_name} has no settings of its own")
        return {}
    try:
        own = steps.connection_settings.model_validate(settings)
    except ValidationError as exc:
        refusals = refusals_text(steps.connection_settings, exc, given=settings)
        raise ValueError(f"settings are not valid for {entry.display_name}: {refusals}") from exc
    if steps.check_connection_settings is not None:
        steps.check_connection_settings(own)
    return own.model_dump(mode="json", exclude_unset=True, exclude_none=True)
