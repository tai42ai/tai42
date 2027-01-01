"""The page kind ``chat``: a web route's chat page, published at an address of its own."""

from __future__ import annotations

from urllib.parse import quote

from tai42_contract.app import tai42_app
from tai42_contract.interactions.models.media import MEDIA_ROUTE_PREFIX

from tai42_channel_web.channel_door import CHANNEL_NAME
from tai42_channel_web.routes.dtos import _IDENTITY_REQUIREMENT, _clean_identity
from tai42_channel_web.routes.page_routes import CHAT_PATH


class PublishedChat:
    """The chat page as a page kind; its target is the identity of a web route."""

    name = "chat"
    label = "Chat"
    target_help = "The identity of one of your web routes. The chat answers at the new address."

    def __init__(self, mount_base: str) -> None:
        """Serve the pages under ``mount_base``, the path the platform serves the channel at."""
        self._mount_base = mount_base
        self.path_prefixes = (f"{mount_base}/", MEDIA_ROUTE_PREFIX)

    def page_path(self, target: str) -> str:
        """The path of the chat page of the identity ``target``, a ``/`` in it sent as ``%2F``."""
        return f"{self._mount_base}{CHAT_PATH}/{quote(target, safe='')}"

    async def check_target(self, target: str | None, *, owner: str) -> str:
        """The canonical identity ``target`` names; ``ValueError`` unless ``owner`` reads its web route."""
        identity = None if target is None else _clean_identity(target)
        if identity is None:
            raise ValueError(_IDENTITY_REQUIREMENT)
        if not await tai42_app.conversations.reads_route(CHANNEL_NAME, identity, principal=owner):
            raise ValueError(f"no web route of yours has the identity {identity}")
        return identity
