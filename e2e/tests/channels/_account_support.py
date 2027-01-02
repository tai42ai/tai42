"""What the account sets drive the two fixture channels with: a person holding accounts, an account connected on each
way, a route that echoes, and what the channels recorded of their sends and reads."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, override
from urllib.parse import urlencode

from tai42_e2e.channel_doors import taken_at_door
from tai42_e2e.connections import complete, start_connect
from tai42_e2e.echo_routes import echo_route_body
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_owned, signed_in_member
from tai42_e2e.probe_records import decoded_records, wait_decoded_records
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_as
from tai42_e2e_fixtures.account_channel import AccountPost, reads_key, sends_key
from tai42_e2e_fixtures.line_steps import OUT_OF_USE_EVENT, line_identity
from tai42_e2e_fixtures.two_way_steps import ACCOUNT_EXTRA, KEY_EXTRA, account_key
from tai42_e2e_kinds.names import (
    LINE_CHANNEL,
    LINE_CONNECTOR,
    LINE_FIELD,
    LINE_WAY,
    TWO_WAY_CHANNEL,
    TWO_WAY_CHANNEL_CONNECTOR,
    TWO_WAY_FIELD,
    TWO_WAY_PASTE_WAY,
    TWO_WAY_SIGNUP_FIELD,
    TWO_WAY_SIGNUP_WAY,
)
from tai42_e2e_waiting import wait_for_async

from ._support import opened_page

#: Each fixture channel's connector.
CONNECTOR_OF = {LINE_CHANNEL: LINE_CONNECTOR, TWO_WAY_CHANNEL: TWO_WAY_CHANNEL_CONNECTOR}

#: How long a send, a state or a record of an account is waited for.
ACCOUNT_DEADLINE = 30.0


@dataclass(frozen=True)
class Holder:
    """A person signed in who holds accounts, and one key of theirs."""

    principal: str
    api: ApiClient
    key_id: str
    token: str

    def on(self, stack: TaiStack, port: int) -> ApiClient:
        """Their client on the worker at ``port``."""
        return self.api.at(stack.origin(port))


async def holder(stack: TaiStack, uniq: Callable[[str], str], *, role: str = "editor") -> Holder:
    """A new ``role`` member of ``stack``, signed in, with a key that has their grants."""
    principal, api = await signed_in_member(stack, stack.api(), uniq, role=role)
    key_id, token = await mint_owned(api, uniq, scopes=["*"] if role == "admin" else None)
    return Holder(principal, api, key_id, token)


def slug(uniq: Callable[[str], str], prefix: str) -> str:
    """A unique name a route may bear."""
    return uniq(prefix).replace("_", "-")


async def connect_line(api: ApiClient, line_key: str) -> dict[str, Any]:
    """Connect the line of ``line_key``, ``api``'s caller's; the record."""
    return await start_connect(api, LINE_CONNECTOR, way=LINE_WAY, fields={LINE_FIELD: line_key})


def line_message(uniq: Callable[[str], str], line_key: str, sender: str, text: str) -> AccountPost:
    """``sender``'s message to the line of ``line_key``."""
    return AccountPost(account=line_identity(line_key), message_id=uniq("message"), client_address=sender, text=text)


async def put_out_of_use(stack: TaiStack, uniq: Callable[[str], str], account: str, *, port: int | None = None) -> None:
    """Have the service report the line ``account`` out of use at the door on ``port``, replica A's by default."""
    event = AccountPost(account=account, message_id=uniq("message"), event=OUT_OF_USE_EVENT)
    assert (await taken_at_door(stack, port or stack.port_a, LINE_CHANNEL, event)).ended == "event"


async def paste_account(api: ApiClient, account: str) -> dict[str, Any]:
    """Connect the two-way ``account`` by its key; the record."""
    fields = {TWO_WAY_FIELD: account_key(account)}
    return await start_connect(api, TWO_WAY_CHANNEL_CONNECTOR, way=TWO_WAY_PASTE_WAY, fields=fields)


class _HiddenInputs(HTMLParser):
    """The hidden inputs of a page's form."""

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, str] = {}

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = dict(attrs)
        name = given.get("name")
        if tag == "input" and given.get("type") == "hidden" and name is not None:
            self.values[name] = given.get("value") or ""


async def sign_up(start_api: ApiClient, complete_api: ApiClient, account: str, pin: str) -> tuple[int, dict[str, Any]]:
    """Sign the two-way ``account`` up on the service's page, started through one client and ended through the other:
    the completion's status and body."""
    started = await start_connect(
        start_api, TWO_WAY_CHANNEL_CONNECTOR, way=TWO_WAY_SIGNUP_WAY, fields={TWO_WAY_SIGNUP_FIELD: pin}
    )
    return await end_sign_up(complete_api, started["authorize_url"], account)


async def end_sign_up(
    complete_api: ApiClient, authorize_url: str, account: str, *, key: str | None = None
) -> tuple[int, dict[str, Any]]:
    """End the sign-up whose page is at ``authorize_url`` with ``account``, the service yielding its first key or
    ``key``: the completion's status and body."""
    named = {"account": account} if key is None else {"account": account, "key": key}
    page = await opened_page(f"{authorize_url}&{urlencode(named)}")
    assert page.status_code == 200, page.text
    form = _HiddenInputs()
    form.feed(page.text)
    extras = {name: form.values[name] for name in (ACCOUNT_EXTRA, KEY_EXTRA)}
    return await complete(complete_api, form.values, extras)


async def echo_route(owner: Holder, name: str, channel: str, connection_id: str) -> dict[str, Any]:
    """Write ``owner``'s route ``name`` echoing on the account of ``connection_id``; the write's answer."""
    body = echo_route_body(channel=channel, runs_as=owner.key_id, connection_id=connection_id)
    return await owner.api.post(f"/api/conversations/{name}", json=body)


def sends_to(stack: TaiStack, channel: str, address: str) -> list[dict[str, Any]]:
    """Every send ``channel`` handed its medium for ``address`` so far, oldest first."""
    return decoded_records(stack, sends_key(CONNECTOR_OF[channel], address))


async def wait_sends_to(stack: TaiStack, channel: str, address: str, *, count: int = 1) -> list[dict[str, Any]]:
    """The sends ``channel`` handed its medium for ``address``, once at least ``count`` are recorded."""
    return await wait_decoded_records(
        stack, sends_key(CONNECTOR_OF[channel], address), count=count, deadline=ACCOUNT_DEADLINE
    )


def reads_of(stack: TaiStack, channel: str, named: str) -> list[str]:
    """What ``channel`` read the connection ``named``, by its account or, for the default one, its id, for: each read's
    act, oldest first."""
    return [read["by"] for read in decoded_records(stack, reads_key(CONNECTOR_OF[channel], named))]


async def record_value(stack: TaiStack, key: str, value: str) -> None:
    """Push ``value`` under the probe ``key``, where a fixture reads it."""
    recorded = await call_as(stack, stack.auth_token, "e2e_record", {"key": key, "value": value})
    assert not recorded.is_error, recorded.content


def thread_of(route: str, address: str) -> str:
    """The id of the thread of ``address`` on ``route``."""
    return f"bridge:{route}:{address}"


async def transcript_of(api: ApiClient, route: str, address: str) -> list[dict[str, Any]]:
    """Every record of the thread of ``address`` on ``route``, oldest first, as ``api``'s caller reads it."""
    query = urlencode({"thread_id": thread_of(route, address), "order": "asc"})
    return (await api.get(f"/api/conversations/{route}/transcript?{query}"))["items"]


async def _failed_on(api: ApiClient, route: str) -> list[dict[str, Any]]:
    listing = await api.get("/api/conversations/messages/failed")
    return [item for item in listing["items"] if item["route_name"] == route]


async def wait_failed_saying(owner: Holder, route: str, words: str) -> dict[str, Any]:
    """The record of ``route`` that says ``words``, once its owner's failed listing holds it."""

    async def failed() -> dict[str, Any] | None:
        return next((item for item in await _failed_on(owner.api, route) if words in (item["answer"] or "")), None)

    return await wait_for_async(
        failed, deadline=ACCOUNT_DEADLINE, message=f"no failed record on route {route} says {words}"
    )


async def wait_failed_reply(api: ApiClient, route: str) -> dict[str, Any]:
    """The one reply of ``route`` whose delivery failed, once the failed listing of its owner, ``api``'s caller, holds
    it.

    The notice a refused reply owes the participant is a send record of its own, listed beside it where it fails too."""

    async def failed() -> dict[str, Any] | None:
        replies = [item for item in await _failed_on(api, route) if item.get("sent_by") is None]
        assert len(replies) <= 1, f"more than one failed reply on {route}: {replies}"
        return replies[0] if replies else None

    return await wait_for_async(failed, deadline=ACCOUNT_DEADLINE, message=f"no failed reply on route {route}")
