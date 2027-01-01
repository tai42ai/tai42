"""In-memory conversation routing-row store — a null backend that refuses every operation."""

from typing import override

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations.managers.base_conversations_manager import BaseConversationsManager
from tai42_skeleton.conversations.route_ownership import RouteOwnership
from tai42_skeleton.operations.errors import NotSupportedError

# A capability the deployment does not provide (501), not a transient outage (503).
_IN_MEMORY_REFUSAL = "conversation routes require the redis conversations backend"


class InMemoryConversationsManager(BaseConversationsManager):
    """The in-memory routing-row store: a null backend refusing every operation with a typed 501.

    A durable routing table cannot live per-process.
    """

    @property
    @override
    def durable(self) -> bool:
        """``False``: nothing outlives the process, so no store is served."""
        return False

    @override
    async def put_route(self, route: ConversationRoute) -> bool:
        """Refuse to store ``route``; the in-memory backend has no durable routing table (501)."""
        raise NotSupportedError(_IN_MEMORY_REFUSAL)

    @override
    async def rewrite_route(self, route: ConversationRoute) -> bool:
        """Refuse to rewrite ``route``; the in-memory backend has no routing table (501)."""
        raise NotSupportedError(_IN_MEMORY_REFUSAL)

    @override
    async def get_route(self, route_name: str) -> ConversationRoute | None:
        """Refuse to look up ``route_name``; the in-memory backend has no routing table (501)."""
        raise NotSupportedError(_IN_MEMORY_REFUSAL)

    @override
    async def route_ownership(self, route_name: str) -> RouteOwnership | None:
        """Refuse to look up ``route_name``; the in-memory backend has no routing table (501)."""
        raise NotSupportedError(_IN_MEMORY_REFUSAL)

    @override
    async def delete_route(self, route_name: str) -> bool:
        """Refuse to delete ``route_name``; the in-memory backend has no routing table (501)."""
        raise NotSupportedError(_IN_MEMORY_REFUSAL)

    @override
    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        """Refuse to list routes; the in-memory backend has no routing table (501)."""
        raise NotSupportedError(_IN_MEMORY_REFUSAL)
