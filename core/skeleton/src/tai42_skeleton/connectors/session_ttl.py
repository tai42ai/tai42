"""How long a connector's connections live without being used."""

from __future__ import annotations

from datetime import timedelta

from tai42_skeleton.connectors.providers.registry import get_connector
from tai42_skeleton.connectors.settings import connector_engine_config


def session_ttl(connector_id: str) -> timedelta:
    """The session life ``connector_id`` declares, else the installation's; a connector held no more has none."""
    try:
        own = get_connector(connector_id).descriptor.session_ttl
    except KeyError:
        own = None
    return connector_engine_config().max_session_ttl if own is None else own


__all__ = ["session_ttl"]
