"""The read of the connection a conversation route names, for the route's owner."""

from __future__ import annotations

from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import CONNECTION_KIND, ResolvedConnection
from tai42_kit.ownership.held_names import held_name_gone

from tai42_skeleton.connectors.runtime.resolver import resolve_named_connection
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError, load_connection


class RouteConnectionRefusedError(Exception):
    """The connection a route names cannot be used by the route's owner; ``text`` is what the person reads."""

    def __init__(self, text: str) -> None:
        """Build the error from the refusal's own ``text``."""
        super().__init__(text)
        self.text = text


async def read_route_connection(connection_id: str, owner: str) -> ResolvedConnection:
    """The connection ``connection_id`` as the resolver serves it to ``owner``, the route's owner.

    A refusal raises :class:`RouteConnectionRefusedError` with the resolver's text, or, where no
    connection stands under the id, the text of a held name that is gone: the resolver answers both
    a connection gone and one out of the owner's reach alike.
    """
    try:
        return await resolve_named_connection(connection_id, owner)
    except ConnectionRefusedByResolverError as refusal:
        raise RouteConnectionRefusedError(await _refusal_text(connection_id, refusal)) from refusal


async def _refusal_text(connection_id: str, refusal: ConnectionRefusedByResolverError) -> str:
    try:
        await load_connection(connection_id)
    except ConnectionNotFoundError:
        return held_name_gone(CONNECTION_KIND.noun.one, connection_id)
    return str(refusal)


__all__ = ["RouteConnectionRefusedError", "read_route_connection"]
