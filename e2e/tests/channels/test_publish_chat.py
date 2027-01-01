"""A web route's chat published at an address of its own, end to end.

The page kind ``chat`` serves the route's chat page at the root of the publication's address, and the page's doors and
the pictures an agent sends on that same host. Its target is a web route the publication's owner reads.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.channel_recordings import recording_route_body
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.media_references import MEDIA_REFERENCE
from tai42_e2e.publications import (
    NOTHING_HERE,
    PUBLICATIONS_PATH,
    assert_page,
    create_publication,
    publication_name,
    visit,
)
from tai42_e2e.session_setup import INPUT_CALLS, account, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.webchat import WebChatClient
from tai42_e2e_fixtures.media_results import PNG_BYTES, PNG_DATA_URL

pytestmark = pytest.mark.needs(
    "kind:accounts",
    "kind:channels:web",
    "kind:identity",
    "kind:publishing",
    "setting:TAI_PUBLICATIONS_DOMAIN",
    "setting:agent-kind:e2e-fake-kind",
    "setting:conversations:redis",
    "setting:seeded-access-control",
    "store:redis",
)

#: How long the visitor's stream is read for what a turn sends.
_TURN_DEADLINE = 40.0


async def _web_route(api: ApiClient, uniq: Callable[[str], str], **agent: Any) -> str:
    """A web route of the caller's to a template of the fake kind with the fields ``agent``; its identity."""
    identity = uniq("chat-site").replace("_", "-")
    runs_as, _key = await mint_admin_key(api, uniq)
    route = recording_route_body(
        channel="web",
        our_identity=identity,
        target_kind="agent",
        target_name=await template(api, uniq, **agent),
        runs_as=runs_as,
    )
    await api.post(f"/api/conversations/{uniq('chat-route').replace('_', '-')}", json=route)
    return identity


async def _publish_chat(api: ApiClient, uniq: Callable[[str], str], identity: str) -> str:
    """Publish the chat of the web route ``identity``; its address."""
    return (await create_publication(api, publication_name(uniq), "chat", target=identity))["address"]


async def _open_at(stack: TaiStack, address: str, identity: str) -> tuple[WebChatClient, str]:
    """A visitor who opened ``address``, where the chat ``identity`` is published, and the page they read."""
    web, page = await WebChatClient.open_page(
        stack.origin(stack.port_b), identity, store_url=stack.resources.redis_url, published_url=address
    )
    assert page.status_code == 200, page.text
    return web, page.text


async def test_a_visitor_talks_to_the_agent_at_the_published_address(
    bridge_publishing_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root = bridge_publishing_stack
    api = stack.api(stack.port_b)
    identity = await _web_route(api, uniq)
    address = await _publish_chat(api, uniq, identity)

    web, page = await _open_at(stack, address, identity)
    assert f'data-identity="{identity}"' in page
    entry = re.search(r'src="/api/channels/web/assets/([^"]+)"', page)
    assert entry is not None, page
    assert (await web.asset(entry.group(1))).status_code == 200

    text = uniq("chat-text")
    sent = await web.send(text)
    assert sent.status_code == 200, sent.text
    await web.frames(
        until=lambda event, data: event == "chat.message" and data["direction"] == "out" and text in data["text"],
        deadline=_TURN_DEADLINE,
    )

    # The platform's other paths are not the chat's.
    assert_page(await visit(stack, f"{address}{PUBLICATIONS_PATH}", port=stack.port_b), NOTHING_HERE)


@pytest.mark.needs("setting:router:notifications", "setting:tool:notify_user")
async def test_a_picture_the_agent_sends_shows_at_the_published_address(
    bridge_publishing_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root = bridge_publishing_stack
    api = stack.api(stack.port_b)
    identity = await _web_route(api, uniq, tools=["notify_user"], kind_settings=INPUT_CALLS)
    web, _page = await _open_at(stack, await _publish_chat(api, uniq, identity), identity)

    caption = uniq("chat-picture")
    picture = {
        "message": caption,
        "channel": "web",
        "recipient": web.recipient,
        "media": [{"kind": "image", "url": PNG_DATA_URL}],
    }
    sent = await web.send(json.dumps({"tool": "notify_user", "arguments": picture}))
    assert sent.status_code == 200, sent.text
    frames = await web.frames(
        until=lambda event, data: event == "chat.media" and data["text"] == caption, deadline=_TURN_DEADLINE
    )

    url = frames[-1][1]["media"][0]["url"]
    assert MEDIA_REFERENCE.fullmatch(url), url
    shown = await web.get_media(url)
    assert shown.status_code == 200, shown.text
    assert shown.headers["content-type"] == "image/png"
    assert shown.content == PNG_BYTES


async def test_a_chat_of_a_route_the_caller_does_not_read_is_refused(
    bridge_publishing_stack: tuple[TaiStack, str], uniq: Callable[[str], str]
) -> None:
    stack, _root = bridge_publishing_stack
    identity = await _web_route(stack.api(stack.port_b), uniq)
    _user_id, other = await account(stack, uniq)

    refused = await other.request_raw(
        "POST", PUBLICATIONS_PATH, json={"name": publication_name(uniq), "kind": "chat", "target": identity}
    )

    assert refused.status_code == 400, refused.text
    assert refused.json() == {"error": f"no web route of yours has the identity {identity}", "field": "target"}
