"""The acts the vendor channels' account cases share: the name a connector's refusals open with, what a sign-up page's
address carries, a route that answers an account's messages, what the vendor's reports make of an answer, and an
account's own limit on the pictures it takes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final
from urllib.parse import parse_qs, urlsplit

import pytest

from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.connections import connector_directory, set_connection_settings
from tai42_e2e.echo_routes import echo_route_body
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_admin_key
from tai42_e2e.route_reply_texts import TOO_LARGE_TEXT
from tai42_e2e.waiting import wait_for_async

from ._account_support import transcript_of

#: What a vendor reports of one message, in its order, each report with what the message's answer then stands at.
REPORTS_OF_ONE_MESSAGE: Final = pytest.mark.parametrize(
    "reports",
    [
        [("sent", "provisional"), ("delivered", "delivered"), ("read", "delivered")],
        [("sent", "provisional"), ("failed", "failed")],
    ],
    ids=["read", "failed"],
)


async def display_name(api: ApiClient, connector_id: str) -> str:
    """The name a refusal of a step of the connector opens with."""
    return str((await connector_directory(api))[connector_id]["display_name"])


def flow_of(authorize_url: str) -> dict[str, str]:
    """What a sign-up page's address carries: the flow's ``state`` and its ``operation``."""
    return {name: values[0] for name, values in parse_qs(urlsplit(authorize_url).query).items()}


async def answering_route(api: ApiClient, uniq: Callable[[str], str], channel: str, connection_id: str) -> str:
    """Answer each text that reaches the account of ``connection_id`` with the text itself; the route's name."""
    runs_as, _token = await mint_admin_key(api, uniq)
    route = uniq("account-route").replace("_", "-")
    body = echo_route_body(channel=channel, runs_as=runs_as, connection_id=connection_id)
    await api.post(f"/api/conversations/{route}", json=body)
    return route


async def answer_standing(api: ApiClient, route: str, person: str) -> tuple[str, dict[str, str]]:
    """What the one answer to ``person`` on ``route`` stands at, and what each of its messages was reported as."""
    # A failed answer's notice to the person is a send record of its own beside it.
    (answer,) = [item for item in await transcript_of(api, route, person) if item.get("sent_by") is None]
    return answer["delivery_status"], answer["receipts"]


async def wait_answer_unreported(api: ApiClient, route: str, person: str) -> None:
    """Wait until the one answer to ``person`` on ``route`` is sent whole, with nothing reported of it."""

    async def sent() -> bool:
        return await answer_standing(api, route, person) == ("provisional", {})

    await wait_for_async(sent, deadline=15.0, message=f"the answer to {person} on {route} never awaited its report")


async def assert_each_report_counts(
    api: ApiClient,
    route: str,
    person: str,
    message_id: str,
    reports: list[tuple[str, str]],
    post: Callable[[str], Awaitable[None]],
) -> None:
    """``post`` each of ``reports`` of the message ``message_id``, the one answer to ``person``; each is taken."""
    await wait_answer_unreported(api, route, person)
    for status, standing in reports:
        await post(status)
        receipts = {} if standing == "provisional" else {message_id: standing}
        assert await answer_standing(api, route, person) == (standing, receipts), status


async def assert_own_image_limit_counts(
    api: ApiClient,
    connection_id: str,
    post_picture: Callable[[], Awaitable[None]],
    said: Callable[[], list[str]],
    *,
    answer: str = "[image]",
) -> None:
    """``post_picture`` sends the account :data:`TINY_PNG`, which the installation's limit takes: refused while the
    connection's own limit is a byte under it, taken and answered with ``answer`` once that is cleared. ``said`` is
    all the person was sent."""

    async def told(texts: list[str]) -> None:
        async def reached() -> bool:
            return len(said()) >= len(texts)

        await wait_for_async(reached, deadline=20.0, message=lambda: f"the person was sent {said()}, not {texts}")
        assert said() == texts

    own = {"media": {"max_image_bytes": len(TINY_PNG) - 1}}
    assert await set_connection_settings(api, connection_id, own) == own
    await post_picture()
    await told([TOO_LARGE_TEXT])

    assert await set_connection_settings(api, connection_id, {}) == {}
    await post_picture()
    await told([TOO_LARGE_TEXT, answer])
