"""How long an ended session stays: its template version's own retention, else the installation's."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.sessions.settings import sessions_settings

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.held import HeldSession


def retention_seconds(held: HeldSession) -> int:
    """The retention of the held session, in seconds; the installation's too where it is held without a template."""
    try:
        own = held.template.retention_seconds
    except LookupError:
        own = None
    return sessions_settings().retention_seconds if own is None else own


__all__ = ["retention_seconds"]
