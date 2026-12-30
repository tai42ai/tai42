"""A web notify with a ``data:image``, stored by reference, end to end.

``notify_user(channel="web", media=[data:image])`` decodes the inline image once, holds
the bytes under a random capability id, and appends ONE ``chat.media`` card to the visitor's
transcript whose media url is the served reference as the platform keeps it
(``/api/interactions/media/<id>``) — the visitor's browser fetches it from the deployment that
serves the page, never the inline bytes. The served-media door returns the exact
bytes with the right mime. The web channel is driven because its own public routes ARE the
medium — the visitor's SSE stream is the card surface.
"""

from __future__ import annotations

import base64
from collections.abc import Callable

import httpx
import pytest

from tai42_e2e.media_references import MEDIA_REFERENCE
from tai42_e2e.webchat import WebChatClient

from ._bridge_support import BridgeHarness

_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
_DATA_IMAGE = "data:image/png;base64," + base64.b64encode(_PNG_BYTES).decode()


def _base_url(bridge: BridgeHarness) -> str:
    return bridge.stack.origin(bridge.stack.port_b)


pytestmark = pytest.mark.needs(
    "kind:channels:web",
    "kind:identity",
    "setting:router:notifications",
    "setting:seeded-access-control",
    "store:redis",
)


async def test_web_notify_data_image_stored_by_reference_and_served(
    bridge: BridgeHarness, uniq: Callable[[str], str]
) -> None:
    web, page = await WebChatClient.open_page(
        _base_url(bridge), uniq("l26-site").replace("_", "-"), store_url=bridge.stack.resources.redis_url
    )
    assert page.status_code == 200, page.text

    message = uniq("l26-shot")
    # The agent-initiated notify carries an inline data:image; the notify seam stores it by
    # reference and swaps the url for that served reference before the card is built.
    await bridge.api().post(
        "/api/notifications",
        json={
            "message": message,
            "channel": "web",
            "recipient": web.recipient,
            "media": [{"kind": "image", "url": _DATA_IMAGE, "caption": "chart"}],
        },
    )

    def _is_card(event: str, data: dict) -> bool:
        return event == "chat.media" and data.get("text") == message

    frames = await web.frames(until=_is_card)
    card = next(data for event, data in frames if _is_card(event, data))
    media_item = card["media"][0]
    assert media_item["kind"] == "image"
    assert media_item.get("caption") == "chart"
    # The delivered url is the served reference as the platform keeps it — never the inline
    # data: bytes.
    served_url = media_item["url"]
    assert MEDIA_REFERENCE.fullmatch(served_url), served_url

    # The served-media door returns the exact bytes with the right mime (the id IS the
    # secret; no auth needed).
    async with httpx.AsyncClient(timeout=5.0) as client:
        served = await client.get(_base_url(bridge) + served_url)
    assert served.status_code == 200, served.text
    assert served.headers["content-type"] == "image/png"
    assert served.content == _PNG_BYTES
