"""Shared helpers for the messaging-bridge cross-repo suite.

The bridge routes an inbound message — from an authed API caller or a registered channel
adapter — to its target's turn, whose answer is durably stored and delivered back. Every leg
drives one seam of that path end to end over the live ``bridge_stack`` (access control ON,
the redis conversations backend, the twilio + whatsapp + web channel plugins — twilio and
whatsapp on their in-process stubs, web on its own public routes —, and the fake agent kind).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import urlencode

import httpx

from tai42_e2e.channel_doors import (
    TWILIO_INBOUND_PATH,
    WHATSAPP_INBOUND_PATH,
    post_inbound,
    telegram_inbound_path,
    twilio_status_path,
)
from tai42_e2e.channel_stubs import SLACK_TEAM, FakeSlack, FakeTelegram, FakeTwilio, FakeWhatsApp
from tai42_e2e.channel_stubs.whatsapp import FlowExchange
from tai42_e2e.connections import CHANNEL_CONNECTORS, connected_account, start_connect
from tai42_e2e.fresh_digits import fresh_digits
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import BRIDGE_TWILIO_FROM, TELEGRAM_BOT_ID, channel_account_fields
from tai42_e2e.probe_records import decoded_records, wait_decoded_records
from tai42_e2e.provider_stub import SignedInbound
from tai42_e2e.recorded_sends import wait_one_send
from tai42_e2e.session_rows import opened_by
from tai42_e2e.session_setup import template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e.webchat import WebChatClient

# A status counts by its message id: the address names the number whose account signs it.
TWILIO_STATUS_PATH = twilio_status_path(BRIDGE_TWILIO_FROM)
WHATSAPP_FLOW_DATA_PATH = "/api/channels/whatsapp/flow-data"
TELEGRAM_INBOUND_PATH = telegram_inbound_path(TELEGRAM_BOT_ID)

# Fixed, generic pairing-turn replies (each mirrors the turn engine's own constant); a
# pairing leg matches the delivered answer against these. They carry no per-test marker, so a
# leg waiting on one scopes the wait by recipient (``wait_send_to``) to keep another
# conversation's identical reply on the shared stack from being counted.
LINK_REPLY_PREFIX = "Your pairing code is "
LINKED_TEXT = "Done — this conversation is now linked to your other one."
UNLINKED_TEXT = "Done — this conversation is no longer linked."
NOT_LINKED_TEXT = "This conversation is not linked to anything, so there is nothing to unlink."
# The UNIFORM redeem refusal — an unknown / expired / already-redeemed / throttled code all
# read the same, so a redeem reply reveals no oracle.
INVALID_CODE_TEXT = "That pairing code is not valid. It may have expired or already been used."

# The pair-code shape (``LINK-`` + 8 ``[A-Z0-9]``), matched as a whole token — a leg pulls
# the minted code out of a link reply or a rendered greeting with this.
PAIR_CODE_RE = re.compile(r"\bLINK-[A-Z0-9]{8}\b")


# A Flow action payload value that is exactly one dynamic reference (``${form.x}`` / ``${data.x}``).
_FLOW_REFERENCE_RE = re.compile(r"^\$\{(form|data)\.([A-Za-z0-9_]+)\}$")


def whatsapp_flow_action_request(
    flow_json: dict[str, Any],
    *,
    screen: str,
    flow_token: str,
    form: dict[str, Any],
    data: dict[str, Any],
    control: str | None = None,
) -> dict[str, Any]:
    """The decrypted ``data_exchange`` request Meta posts when the person fires an action of a published Flow.

    The action is ``screen``'s Footer ``on-click-action``, or the ``on-select-action`` of the
    component named ``control`` on that screen; it must be a ``data_exchange``. Its payload is
    resolved the way the vendor resolves it: a literal rides as is, ``${form.x}`` reads what the
    person entered in ``form`` and ``${data.k}`` reads the screen's ``data`` (the send's
    ``flow_action_payload`` data on the entry screen, else the data the endpoint answered with).
    A reference to a value the leg did not supply, a person's entry the action never forwards,
    or any other dynamic text fails the leg, so a wrong payload in the published Flow reds.
    """
    screens = [entry for entry in flow_json["screens"] if entry["id"] == screen]
    assert len(screens) == 1, f"the Flow has no single screen {screen!r}"
    children = screens[0]["layout"]["children"]
    if control is None:
        footers = [child for child in children if child.get("type") == "Footer"]
        assert len(footers) == 1, f"screen {screen!r} carries {len(footers)} Footers"
        action = footers[0]["on-click-action"]
    else:
        named = [child for child in children if child.get("name") == control]
        assert len(named) == 1, f"screen {screen!r} carries {len(named)} components named {control!r}"
        assert "on-select-action" in named[0], f"{control!r} on {screen!r} fires no on-select-action"
        action = named[0]["on-select-action"]
    assert action["name"] == "data_exchange", f"the action is {action['name']!r}, not a data_exchange"
    resolved: dict[str, Any] = {}
    forwarded: set[str] = set()
    for key, value in action["payload"].items():
        reference = _FLOW_REFERENCE_RE.match(value) if isinstance(value, str) else None
        if reference is None:
            assert not (isinstance(value, str) and "${" in value), f"payload {key!r} carries dynamic text {value!r}"
            resolved[key] = value
            continue
        source, name = reference.groups()
        supplied = form if source == "form" else data
        assert name in supplied, f"payload {key!r} reads ${{{source}.{name}}}, which the leg did not supply"
        resolved[key] = supplied[name]
        if source == "form":
            forwarded.add(name)
    unforwarded = set(form) - forwarded
    assert not unforwarded, f"the action forwards none of the entries {sorted(unforwarded)!r}"
    return {"version": "3.0", "action": "data_exchange", "screen": screen, "flow_token": flow_token, "data": resolved}


def flow_components_of_type(flow_json: dict[str, Any], ctype: str) -> list[dict[str, Any]]:
    """Every layout component of type ``ctype`` across the Flow's screens, in document order.

    A ``visibleWhen`` field renders under one or more nested ``If`` components; their ``then``
    lists are descended so a component is found whether or not it is conditionally gated.
    """
    out: list[dict[str, Any]] = []

    def _walk(children: list[dict[str, Any]]) -> None:
        for child in children:
            if child.get("type") == "If":
                _walk(child.get("then", []))
            elif child.get("type") == ctype:
                out.append(child)

    for screen in flow_json["screens"]:
        _walk(screen["layout"]["children"])
    return out


def extract_pair_code(text: str) -> str:
    """The single ``LINK-XXXXXXXX`` pair code carried in ``text`` (a link reply or a
    greeting). Raises unless EXACTLY one is present — a leg that asked for a code never
    proceeds on a wrong, absent, or ambiguous one."""
    matches = PAIR_CODE_RE.findall(text)
    assert len(matches) == 1, f"expected exactly one pair code in {text!r}, found {matches!r}"
    return matches[0]


@dataclass
class BridgeHarness:
    """One booted bridge stack bound to its channel stubs and the seeded root token — the handle
    every leg drives."""

    stack: TaiStack
    root_token: str
    fake_twilio: FakeTwilio
    fake_whatsapp: FakeWhatsApp
    # Present only on the media-bridge profile (all four channels); ``None`` on the plain bridge
    # profile, which loads twilio + whatsapp + web alone.
    fake_telegram: FakeTelegram | None = None
    fake_slack: FakeSlack | None = None

    # -- the secrets an inbound is signed with ---------------------------------

    @property
    def twilio_secret(self) -> str:
        return channel_account_fields("twilio")["auth_token"]

    @property
    def whatsapp_secret(self) -> str:
        return self.stack.config.env["CHANNEL_WHATSAPP_APP_SECRET"]

    @property
    def telegram_secret(self) -> str:
        return self.stack.config.env["CHANNEL_TELEGRAM_WEBHOOK_SECRET"]

    @property
    def slack_secret(self) -> str:
        return self.stack.config.env["CHANNEL_SLACK_SIGNING_SECRET"]

    @property
    def telegram(self) -> FakeTelegram:
        """The telegram stub, present only on the media-bridge profile (raises otherwise)."""
        assert self.fake_telegram is not None, "the telegram stub requires the media-bridge profile"
        return self.fake_telegram

    @property
    def slack(self) -> FakeSlack:
        """The slack stub, present only on the media-bridge profile (raises otherwise)."""
        assert self.fake_slack is not None, "the slack stub requires the media-bridge profile"
        return self.fake_slack

    @property
    def telegram_our_identity(self) -> str:
        """The connected bot's numeric id: its account, and the identity a bridged turn is sent from."""
        return TELEGRAM_BOT_ID

    @property
    def slack_our_identity(self) -> str:
        """The id of the workspace the connected bot is installed in: its account, and the identity a
        bridged turn is sent from."""
        return SLACK_TEAM

    @property
    def whatsapp_verify_token(self) -> str:
        return self.stack.config.env["CHANNEL_WHATSAPP_VERIFY_TOKEN"]

    # -- HTTP + MCP clients ---------------------------------------------------

    def api(self, *, port: int | None = None, token: str | None = None) -> ApiClient:
        """An admin-API client for a replica (default B), authenticating as the seeded root
        unless ``token`` names another key."""
        client = self.stack.api(port or self.stack.port_b)
        return client if token is None else client.with_token(token)

    # -- key minting ----------------------------------------------------------

    async def mint_key(self, *, user_id: str, scopes: list[str]) -> str:
        """Mint an api key with ``scopes`` through the root client; returns the raw
        ``sk-`` token. The route binds it by its ``user_id`` (the turn runs AS that id)."""
        created = await self.api().post(
            "/api/auth/api-keys",
            json={"user_id": user_id, "description": "e2e bridge key", "scopes": scopes},
        )
        # The create route returns {api_key, key_fingerprint}; the raw token is api_key.
        raw = created["api_key"] if isinstance(created, dict) else created
        assert isinstance(raw, str), f"expected a raw token string, got {created!r}"
        assert raw.startswith("sk-")
        return raw

    async def session_target(self, runs_as: str, **fields: Any) -> str:
        """Mint the key ``runs_as`` and a template of the fake kind it owns, with the template ``fields`` given; the
        template's name.

        A route whose ``agent`` target names it, run as ``runs_as``, opens a session of the template per
        address, whose turn answers its input's text back where its script says no otherwise."""
        token = await self.mint_key(user_id=runs_as, scopes=["e2e-all"])
        return await template(self.api(token=token), lambda prefix: f"{prefix}-{runs_as}", **fields)

    async def route_sessions(self, route_name: str) -> list[dict[str, Any]]:
        """The sessions ``route_name`` opened, as the seeded root's list reads them: a key the root mints is its."""
        rows = (await self.api().get("/api/sessions"))["items"]
        return [row for row in rows if opened_by(row, "route", route_name)]

    async def set_key_scopes(self, user_id: str, scopes: list[str]) -> None:
        """Rewrite a key's scopes in place (the de-scope arm of the auto-revocation leg)."""
        await self.api().put(f"/api/auth/api-keys/{user_id}", json={"scopes": scopes})

    async def delete_key(self, user_id: str) -> None:
        await self.api().delete(f"/api/auth/api-keys/{user_id}")

    # -- accounts --------------------------------------------------------------

    async def connection_id(self, channel: str, account: str) -> str:
        """The root's connection of ``channel``'s ``account``, connected now where none stands."""
        return await connected_account(self.api(), channel, account)

    async def _route_account(self, channel: str, our_identity: str) -> dict[str, str]:
        """What a route on ``channel`` names ``our_identity`` by: its connection where the channel has a connector."""
        if channel in CHANNEL_CONNECTORS:
            return {"connection_id": await self.connection_id(channel, our_identity)}
        return {"our_identity": our_identity}

    # -- route CRUD -----------------------------------------------------------

    async def create_channel_route(
        self,
        *,
        route_name: str,
        agent: str,
        runs_as: str,
        channel: str,
        our_identity: str,
        initial_mode: str | None = None,
        overlap: dict[str, Any] | None = None,
        reply_texts: dict[str, dict[str, str]] | None = None,
        locale: str | None = None,
        token: str | None = None,
        expect: int = 200,
    ) -> Any:
        body: dict[str, Any] = {
            "door": f"channel:{channel}",
            "target_kind": "agent",
            "target_name": agent,
            "runs_as": runs_as,
            **await self._route_account(channel, our_identity),
        }
        # Omitted leaves the route on its ``agent`` default; a leg that wants a
        # ``manual``-from-the-start route names it here.
        if initial_mode is not None:
            body["initial_mode"] = initial_mode
        # Omitted leaves the route on the default (continue/one/no window) overlap policy; an
        # overlap leg names the ``{running, deliver, settle_seconds}`` knobs it drives here.
        if overlap is not None:
            body["overlap"] = overlap
        # Omitted leaves every route reply on its built-in English; a leg that words them names
        # the ``reply_texts`` codes here, each a text per language, and the route's ``locale``.
        if reply_texts is not None:
            body["reply_texts"] = reply_texts
        if locale is not None:
            body["locale"] = locale
        return await self.api(token=token).post(f"/api/conversations/{route_name}", json=body, expect=expect)

    async def create_tool_channel_route(
        self,
        *,
        route_name: str,
        tool: str,
        runs_as: str,
        channel: str,
        our_identity: str,
        start_expr: str | None = None,
        reply_expr: str | None = None,
        resume_expr: str | None = None,
        cancel_expr: str | None = None,
        overlap: dict[str, Any] | None = None,
        reply_texts: dict[str, dict[str, str]] | None = None,
        locale: str | None = None,
        turns_per_hour: int | None = None,
        own_settings: dict[str, int | float] | None = None,
        token: str | None = None,
        expect: int = 200,
    ) -> Any:
        body: dict[str, Any] = {
            "door": f"channel:{channel}",
            "target_kind": "tool",
            "target_name": tool,
            "runs_as": runs_as,
            **await self._route_account(channel, our_identity),
        }
        if start_expr is not None:
            body["start_expr"] = {"content": start_expr}
        if reply_expr is not None:
            body["reply_expr"] = {"content": reply_expr}
        if resume_expr is not None:
            body["resume_expr"] = {"content": resume_expr}
        if cancel_expr is not None:
            body["cancel_expr"] = {"content": cancel_expr}
        # Omitted leaves an address on the deployment's own turn rate, which the bridge profile pins low.
        if turns_per_hour is not None:
            body["turns_per_hour_override"] = turns_per_hour
        # Omitted leaves the route on the installation's conversation settings; a leg that gives the route
        # values of its own names them here, by the setting's name.
        if own_settings is not None:
            body.update(own_settings)
        if overlap is not None:
            body["overlap"] = overlap
        if reply_texts is not None:
            body["reply_texts"] = reply_texts
        if locale is not None:
            body["locale"] = locale
        return await self.api(token=token).post(f"/api/conversations/{route_name}", json=body, expect=expect)

    async def create_api_route(
        self,
        *,
        route_name: str,
        agent: str,
        runs_as: str,
        callback_url: str,
        overlap: dict[str, Any] | None = None,
        token: str | None = None,
        expect: int = 200,
    ) -> Any:
        body: dict[str, Any] = {
            "door": "api:conversations-messages",
            "target_kind": "agent",
            "target_name": agent,
            "runs_as": runs_as,
            "callback_url": callback_url,
        }
        if overlap is not None:
            body["overlap"] = overlap
        return await self.api(token=token).post(f"/api/conversations/{route_name}", json=body, expect=expect)

    async def create_tool_api_route(
        self,
        *,
        route_name: str,
        tool: str,
        runs_as: str,
        callback_url: str | None = None,
        start_expr: str | None = None,
        reply_expr: str | None = None,
        overlap: dict[str, Any] | None = None,
        own_settings: dict[str, int | float] | None = None,
        token: str | None = None,
        expect: int = 200,
    ) -> Any:
        body: dict[str, Any] = {
            "door": "api:conversations-messages",
            "target_kind": "tool",
            "target_name": tool,
            "runs_as": runs_as,
        }
        # Omitted leaves the answer to the poll door.
        if callback_url is not None:
            body["callback_url"] = callback_url
        if start_expr is not None:
            body["start_expr"] = {"content": start_expr}
        if reply_expr is not None:
            body["reply_expr"] = {"content": reply_expr}
        if overlap is not None:
            body["overlap"] = overlap
        if own_settings is not None:
            body.update(own_settings)
        return await self.api(token=token).post(f"/api/conversations/{route_name}", json=body, expect=expect)

    async def set_target_config(
        self,
        *,
        target_kind: str,
        target_name: str,
        multichannel: bool = False,
        greeting_template: str | None = None,
        state_binding: dict[str, Any] | None = None,
        token: str | None = None,
        expect: int = 200,
    ) -> Any:
        """Create-or-replace the per-target conversation config (the multichannel opt-in,
        first-contact greeting and state binding) over the admin door, keyed
        ``(target_kind, target_name)``. The target agent/tool must already exist (the operation
        checks it, as route create does)."""
        return await self.api(token=token).put(
            f"/api/conversation-configs/{target_kind}/{target_name}",
            json={"multichannel": multichannel, "greeting_template": greeting_template, "state_binding": state_binding},
            expect=expect,
        )

    async def get_record(self, route_name: str, message_id: str, *, token: str | None = None, expect: int = 200) -> Any:
        return await self.api(token=token).get(f"/api/conversations/{route_name}/messages/{message_id}", expect=expect)

    async def list_failed(self, *, token: str | None = None, expect: int = 200) -> Any:
        return await self.api(token=token).get("/api/conversations/messages/failed", expect=expect)

    # -- channel inbound synthesis --------------------------------------------

    def twilio_inbound(
        self,
        *,
        our_identity: str,
        client: str,
        text: str,
        valid: bool = True,
        port: int | None = None,
        original_replied_sid: str | None = None,
    ) -> SignedInbound:
        """A genuinely-signed uncorrelated twilio inbound: From ``client`` to the
        deployment number ``our_identity``. The signed URL is the exact door URL on the
        replica the reply is POSTed to. ``original_replied_sid`` makes it a WhatsApp reply
        to that message sid."""
        public_url = f"{self.stack.origin(port or self.stack.port_b)}{TWILIO_INBOUND_PATH}"
        return self.fake_twilio.build_inbound(
            auth_token=self.twilio_secret,
            public_url=public_url,
            twilio_number=our_identity,
            human_number=client,
            text=text,
            valid=valid,
            original_replied_sid=original_replied_sid,
        )

    def twilio_status(
        self, *, message_sid: str, status: str, valid: bool = True, port: int | None = None
    ) -> SignedInbound:
        public_url = f"{self.stack.origin(port or self.stack.port_b)}{TWILIO_STATUS_PATH}"
        return self.fake_twilio.build_status(
            auth_token=self.twilio_secret, public_url=public_url, message_sid=message_sid, status=status, valid=valid
        )

    def whatsapp_inbound(
        self,
        *,
        phone_number_id: str,
        wa_id: str,
        text: str,
        wamid: str | None = None,
        timestamp: int | None = None,
        valid: bool = True,
        context_id: str | None = None,
    ) -> SignedInbound:
        return self.fake_whatsapp.build_inbound(
            app_secret=self.whatsapp_secret,
            phone_number_id=phone_number_id,
            wa_id=wa_id,
            text=text,
            wamid=wamid,
            timestamp=timestamp,
            valid=valid,
            context_id=context_id,
        )

    def whatsapp_interactive_reply(
        self,
        *,
        phone_number_id: str,
        wa_id: str,
        reply_kind: str,
        reply_id: str,
        title: str,
        wamid: str | None = None,
        valid: bool = True,
    ) -> SignedInbound:
        """A genuinely-signed interactive reply (a tapped button or a picked list row)
        from ``wa_id`` to the ``phone_number_id`` the ask was sent FROM. ``reply_id`` is
        the question-bound id the outbound carried; ``title`` the option's visible label."""
        return self.fake_whatsapp.build_interactive_reply(
            app_secret=self.whatsapp_secret,
            phone_number_id=phone_number_id,
            wa_id=wa_id,
            reply_kind=reply_kind,
            reply_id=reply_id,
            title=title,
            wamid=wamid,
            valid=valid,
        )

    def whatsapp_nfm_reply(
        self,
        *,
        phone_number_id: str,
        wa_id: str,
        response: dict[str, Any],
        wamid: str | None = None,
        valid: bool = True,
        context_id: str | None = None,
        response_json: str | None = None,
    ) -> SignedInbound:
        """A genuinely-signed completed-Flow reply (``nfm_reply``) from ``wa_id`` to the
        ``phone_number_id`` the form ask was sent FROM. ``response`` is the filled form
        values (Flow inputs arrive as strings) plus the ``flow_token`` the send carried
        (the form's own). ``context_id`` names the Flow message's wamid.
        ``response_json`` sets the relayed string verbatim in place of the encoded ``response``."""
        return self.fake_whatsapp.build_nfm_reply(
            app_secret=self.whatsapp_secret,
            phone_number_id=phone_number_id,
            wa_id=wa_id,
            response=response,
            wamid=wamid,
            valid=valid,
            context_id=context_id,
            response_json=response_json,
        )

    async def whatsapp_flow_exchange(self, payload: dict[str, Any], *, port: int | None = None) -> dict[str, Any]:
        """POST one encrypted Flow data-endpoint request to a replica (default B) and return its decrypted reply.

        ``payload`` is the decrypted request Meta sends (``action``/``screen``/``flow_token``/``data``),
        encrypted to the stack's Flow business key and signed under its app secret; a non-200 reply
        fails the leg naming the status.
        """
        resp, exchange = await self.whatsapp_flow_request(payload, port=port)
        assert resp.status_code == 200, f"flow data endpoint answered {resp.status_code}: {resp.text}"
        return self.fake_whatsapp.decrypt_flow_response(resp.content, exchange)

    async def whatsapp_flow_request(
        self, payload: dict[str, Any], *, port: int | None = None
    ) -> tuple[httpx.Response, FlowExchange]:
        """POST one encrypted Flow data-endpoint request; its response, whatever its status, and the exchange that
        decrypts a 200's body."""
        exchange = self.fake_whatsapp.build_flow_exchange(
            app_secret=self.whatsapp_secret,
            private_key_pem=self.stack.config.env["CHANNEL_WHATSAPP_FLOW_PRIVATE_KEY"],
            payload=payload,
        )
        return await post_inbound(self.stack, WHATSAPP_FLOW_DATA_PATH, exchange.inbound, port=port), exchange

    def whatsapp_status(
        self, *, phone_number_id: str, wamid: str, status: str, recipient_id: str = "", valid: bool = True
    ) -> SignedInbound:
        return self.fake_whatsapp.build_status(
            app_secret=self.whatsapp_secret,
            phone_number_id=phone_number_id,
            wamid=wamid,
            status=status,
            recipient_id=recipient_id,
            valid=valid,
        )

    # -- media inbound synthesis (media-bridge profile) -----------------------

    def telegram_inbound_text(self, *, chat_id: str, text: str) -> SignedInbound:
        """A genuinely-signed plain text update (an uncorrelated bridge message) from ``chat_id``."""
        assert self.fake_telegram is not None, "telegram_inbound_text requires the media-bridge profile"
        return self.fake_telegram.build_inbound_text(secret=self.telegram_secret, chat_id=chat_id, text=text)

    def telegram_inbound_photo(
        self,
        *,
        chat_id: str,
        file_id: str,
        caption: str | None = None,
        file_size: int | None = None,
        update_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> SignedInbound:
        """A genuinely-signed inbound photo update from ``chat_id``. ``update_id`` may be pinned to
        replay the identical update (a vendor redelivery); ``reply_to_message_id`` sends the photo
        as a reply to that message."""
        assert self.fake_telegram is not None, "telegram_inbound_photo requires the media-bridge profile"
        return self.fake_telegram.build_inbound_photo(
            secret=self.telegram_secret,
            chat_id=chat_id,
            file_id=file_id,
            caption=caption,
            file_size=file_size,
            update_id=update_id,
            reply_to_message_id=reply_to_message_id,
        )

    def telegram_inbound_reply(self, *, chat_id: str, reply_to_message_id: int, text: str) -> SignedInbound:
        """A genuinely-signed text update from ``chat_id`` sent as a reply to ``reply_to_message_id``."""
        assert self.fake_telegram is not None, "telegram_inbound_reply requires the media-bridge profile"
        return self.fake_telegram.build_inbound(
            secret=self.telegram_secret, chat_id=chat_id, reply_to_message_id=reply_to_message_id, text=text
        )

    def telegram_callback_query(
        self, *, chat_id: str, message_id: int, data: str, keyboard: list[list[dict[str, str]]] | None = None
    ) -> SignedInbound:
        """A genuinely-signed inline-keyboard tap on message ``message_id`` in ``chat_id`` carrying
        the tapped button's ``data``; ``keyboard`` is the message's ``inline_keyboard`` rows."""
        assert self.fake_telegram is not None, "telegram_callback_query requires the media-bridge profile"
        return self.fake_telegram.build_callback_query(
            secret=self.telegram_secret, chat_id=chat_id, message_id=message_id, data=data, keyboard=keyboard
        )

    def slack_inbound_text(self, *, channel: str, thread_ts: str, text: str, event_id: str) -> SignedInbound:
        """A genuinely-signed Events API thread reply under ``thread_ts`` on ``channel``."""
        assert self.fake_slack is not None, "slack_inbound_text requires the media-bridge profile"
        return self.fake_slack.build_inbound(
            signing_secret=self.slack_secret, channel=channel, thread_ts=thread_ts, text=text, event_id=event_id
        )

    def slack_interactive(self, *, payload: dict[str, Any]) -> SignedInbound:
        """A genuinely-signed Block Kit interactivity POST carrying ``payload``."""
        assert self.fake_slack is not None, "slack_interactive requires the media-bridge profile"
        return self.fake_slack.build_interactive(signing_secret=self.slack_secret, payload=payload)

    def slack_inbound_files(
        self, *, channel: str, files: list[dict[str, Any]], event_id: str, text: str | None = None
    ) -> SignedInbound:
        """A genuinely-signed ``file_share`` Events API delivery carrying ``files`` on ``channel``."""
        assert self.fake_slack is not None, "slack_inbound_files requires the media-bridge profile"
        return self.fake_slack.build_inbound_files(
            signing_secret=self.slack_secret, channel=channel, files=files, event_id=event_id, text=text
        )

    def twilio_inbound_mms(
        self,
        *,
        our_identity: str,
        client: str,
        media_url: str,
        content_type: str,
        body: str = "",
        port: int | None = None,
    ) -> SignedInbound:
        """A genuinely-signed inbound MMS (one media item) from ``client`` to ``our_identity``."""
        public_url = f"{self.stack.origin(port or self.stack.port_b)}{TWILIO_INBOUND_PATH}"
        return self.fake_twilio.build_inbound_mms(
            auth_token=self.twilio_secret,
            public_url=public_url,
            twilio_number=our_identity,
            human_number=client,
            media_url=media_url,
            content_type=content_type,
            body=body,
        )

    def whatsapp_inbound_image(
        self,
        *,
        phone_number_id: str,
        wa_id: str,
        media_id: str,
        mime_type: str = "image/jpeg",
        caption: str | None = None,
        sha256: str | None = None,
        wamid: str | None = None,
    ) -> SignedInbound:
        """A genuinely-signed inbound image message from ``wa_id`` to ``phone_number_id``."""
        return self.fake_whatsapp.build_inbound_image(
            app_secret=self.whatsapp_secret,
            phone_number_id=phone_number_id,
            wa_id=wa_id,
            media_id=media_id,
            mime_type=mime_type,
            caption=caption,
            sha256=sha256,
            wamid=wamid,
        )


async def post_twilio_text(bridge: BridgeHarness, text: str, *, our_identity: str, client: str, port: int) -> None:
    """POST a signed twilio inbound ``text`` from ``client`` to ``our_identity`` at the door on ``port`` and assert the
    door accepted it."""
    inbound = bridge.twilio_inbound(our_identity=our_identity, client=client, text=text, port=port)
    assert (await post_inbound(bridge.stack, TWILIO_INBOUND_PATH, inbound, port=port)).status_code == 204


async def post_twilio_status(bridge: BridgeHarness, send: dict[str, Any], status: str) -> None:
    """Report ``send`` as ``status`` at the address it named, signed as Twilio signs it, and assert the door took it."""
    callback = send["status_callback"]
    signed = bridge.fake_twilio.build_status(
        auth_token=bridge.twilio_secret, public_url=callback, message_sid=send["sid"], status=status
    )
    path = callback.removeprefix(bridge.stack.origin(bridge.stack.port_b))
    assert (await post_inbound(bridge.stack, path, signed)).status_code == 204


async def twilio_turn(
    bridge: BridgeHarness, text: str, answer: str, *, our_identity: str, client: str, port: int
) -> None:
    """Post a twilio inbound ``text`` (as :func:`post_twilio_text`) and wait until the turn sends ``answer`` back."""
    await post_twilio_text(bridge, text, our_identity=our_identity, client=client, port=port)
    await wait_one_send(bridge.fake_twilio, answer)


async def post_whatsapp(stack: TaiStack, inbound: SignedInbound, *, port: int | None = None) -> None:
    """POST a signed whatsapp ``inbound`` at the door on ``port`` (default B) and assert the door accepted it."""
    response = await post_inbound(stack, WHATSAPP_INBOUND_PATH, inbound, port=port)
    assert response.status_code == 200, response.text


async def new_whatsapp_number(api: ApiClient, uniq: Callable[[str], str], **values: str) -> tuple[str, dict[str, str]]:
    """Connect a number no other case holds, with a token of its own and the ``values`` given: its connection's id and
    all its values."""
    fields = {**channel_account_fields("whatsapp", fresh_digits(15)), "access_token": uniq("token"), **values}
    return str((await start_connect(api, "whatsapp", way="paste", fields=fields))["connection_id"]), fields


async def post_whatsapp_text(bridge: BridgeHarness, text: str, *, phone_number_id: str, wa_id: str, port: int) -> None:
    """POST a signed whatsapp inbound ``text`` from ``wa_id`` to ``phone_number_id`` at the door on ``port`` and assert
    the door accepted it."""
    inbound = bridge.whatsapp_inbound(phone_number_id=phone_number_id, wa_id=wa_id, text=text)
    await post_whatsapp(bridge.stack, inbound, port=port)


def transcript_path(route_name: str, thread_id: str, **query: object) -> str:
    """The transcript door's URL for ``thread_id`` on ``route_name``: the thread id is a QUERY value, encoded exactly
    once by the query parser whatever it holds, beside the window ``query`` names."""
    encoded = urlencode({"thread_id": thread_id, **{key: str(value) for key, value in query.items()}})
    return f"/api/conversations/{route_name}/transcript?{encoded}"


async def answer_record(bridge: BridgeHarness, route_name: str, text: str) -> dict[str, Any] | None:
    """The route owner's transcript item for the answer carrying ``text`` under ``route_name``, or ``None`` while
    none is written yet. The whole record, so it carries ``delivery_status`` and ``receipts``."""
    listing = await bridge.api().get(f"/api/conversations/{route_name}/threads")
    for thread in listing["items"]:
        transcript = await bridge.api().get(transcript_path(route_name, thread["thread_id"]))
        for item in transcript["items"]:
            if text in (item.get("answer") or ""):
                return item
    return None


def thread_delete_path(route_name: str, thread_id: str) -> str:
    """The thread-delete door's URL for ``thread_id`` on ``route_name``."""
    return f"/api/conversations/{route_name}/thread?{urlencode({'thread_id': thread_id})}"


async def route_thread_id(bridge: BridgeHarness, route_name: str, expect_address: str) -> str:
    """The route's single thread id, checked to be the thread of ``expect_address``."""
    listing = await bridge.api().get(f"/api/conversations/{route_name}/threads")
    (thread,) = listing["items"]
    assert thread["client_address"] == expect_address, thread
    return thread["thread_id"]


@asynccontextmanager
async def worded_route(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    *,
    channel: str,
    our_identity: str,
    reply_texts: dict[str, dict[str, str]],
) -> AsyncIterator[None]:
    """An English route on ``our_identity`` carrying ``reply_texts``, for the span of one leg: an identity holds one
    route, and the legs that read the built-in texts run with none."""
    exec_key = uniq("worded-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    route_name = uniq("worded-route").replace("_", "-")
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool="e2e_record",
        runs_as=exec_key,
        channel=channel,
        our_identity=our_identity,
        start_expr='{key: "worded-unused", value: .message}',
        reply_texts=reply_texts,
        locale="en",
    )
    try:
        yield
    finally:
        await bridge.api().delete(f"/api/conversations/{route_name}", expect=200)


def flow_token_id(flow_token: str) -> str:
    """The interaction id in the ``flow_token`` of a question's form, its last part."""
    return flow_token.rpartition(":")[2]


async def create_web_tool_route(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    tag: str,
    *,
    tool: str,
    start_expr: str,
    reply_expr: str | None = None,
    overlap: dict[str, object] | None = None,
    reply_texts: dict[str, dict[str, str]] | None = None,
    locale: str | None = None,
) -> tuple[str, str]:
    """Create a ``target_kind=tool`` web route run by a freshly minted key; returns ``(route name, our_identity)``.
    Each spec gets its own identity so one ``(channel, our_identity)`` pair routes to exactly one route on the shared
    stack."""
    identity = uniq(f"{tag}-site").replace("_", "-")
    route_name = uniq(f"{tag}-route").replace("_", "-")
    exec_key = uniq(f"{tag}-exec")
    await bridge.mint_key(user_id=exec_key, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool=tool,
        runs_as=exec_key,
        channel="web",
        our_identity=identity,
        start_expr=start_expr,
        reply_expr=reply_expr,
        overlap=overlap,
        reply_texts=reply_texts,
        locale=locale,
    )
    return route_name, identity


async def open_visitor(bridge: BridgeHarness, identity: str) -> WebChatClient:
    """Open the web chat page as a fresh first-time visitor and adopt its session."""
    base_url = bridge.stack.origin(bridge.stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=bridge.stack.resources.redis_url)
    assert page.status_code == 200, page.text
    return web


async def get_served_media(stack: TaiStack, url: str, *, port: int | None = None) -> Any:
    """GET a served-media reference (``/api/interactions/media/<id>``, relative) off a replica
    (default B). The capability id IS the secret, so no auth is carried. Returns the raw response."""
    full = f"{stack.origin(port or stack.port_b)}{url}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        return await client.get(full)


async def whatsapp_get_verify(stack: TaiStack, params: dict[str, str], *, port: int | None = None) -> Any:
    """GET the whatsapp inbound door with Meta's subscription-handshake params. Returns
    the raw httpx response (200 echoes ``hub.challenge`` in plaintext; a mismatch is 403)."""
    import httpx

    url = f"{stack.origin(port or stack.port_b)}{WHATSAPP_INBOUND_PATH}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        return await client.get(url, params=params)


async def wait_channel_send_count(fake: Any, text: str, count: int, *, deadline: float = 30.0) -> list[dict]:
    """Wait until ``count`` outbound sends carrying ``text`` are recorded on ``fake`` (a twilio
    or whatsapp stub); assert it settled at exactly ``count`` and return them."""

    async def probe() -> list[dict] | None:
        matches = fake.sends_matching(text)
        return matches if len(matches) >= count else None

    matches = await wait_for_async(
        probe, deadline=deadline, message=f"fewer than {count} sends carrying {text!r} were recorded"
    )
    assert len(matches) == count, f"expected exactly {count} sends carrying {text!r}, saw {len(matches)}"
    return matches


async def wait_send_to(fake: Any, *, to: str, needle: str = "", count: int = 1, deadline: float = 12.0) -> list[dict]:
    """Wait until ``count`` outbound sends addressed to ``to`` and carrying ``needle`` are
    recorded on ``fake`` (a twilio or whatsapp stub); assert it settled at EXACTLY ``count``
    and return them, newest last.

    Scoping by recipient is what makes a fixed platform reply assertable: a link / linked /
    invalid-code text carries no per-test marker, so ``sends_matching`` alone would also
    count another conversation's identical reply on the shared module stack. An empty
    ``needle`` matches every send to ``to``."""

    async def probe() -> list[dict] | None:
        matches = [record for record in fake.sends_matching(needle) if record.get("to") == to]
        return matches if len(matches) >= count else None

    matches = await wait_for_async(
        probe, deadline=deadline, message=f"fewer than {count} sends to {to!r} carrying {needle!r} were recorded"
    )
    assert len(matches) == count, f"expected exactly {count} sends to {to!r} carrying {needle!r}, saw {len(matches)}"
    return matches


async def wait_probe_entries(bridge: BridgeHarness, key: str, count: int, *, deadline: float = 30.0) -> list[dict]:
    """Wait until ``count`` ``e2e_record`` entries appear under ``key``, assert no more did, and return them, oldest
    first — the per-turn payloads an overlap probe RPUSHes in turn order."""
    entries = await wait_decoded_records(bridge.stack, key, count=count, deadline=deadline)
    assert len(entries) == count, f"expected exactly {count} probe entries under {key!r}, saw {len(entries)}"
    return entries


async def wait_record_key_for_value(bridge: BridgeHarness, needle: str, *, deadline: float = 12.0) -> str:
    """The single ``e2e_record`` KEY whose list holds an entry with ``value == needle``,
    returned once it appears. A tool keyed on ``person_id`` writes its state under that id,
    so a marker only one message carried resolves the person id its turn ran under — the
    read a test needs when the key is a value the SUT minted and the harness cannot know
    ahead of the run. Raises unless EXACTLY one key matches; a per-fire marker is unique, so
    two keys would be a cross-turn leak."""

    async def probe() -> str | None:
        hits = {
            key
            for key in bridge.stack.record_keys()
            for record in decoded_records(bridge.stack, key)
            if record.get("value") == needle
        }
        assert len(hits) <= 1, f"marker {needle!r} landed under multiple keys {hits!r}"
        return next(iter(hits)) if hits else None

    return await wait_for_async(
        probe, deadline=deadline, message=f"no e2e_record entry with value {needle!r} was recorded"
    )


async def wait_record_status(
    bridge: BridgeHarness, route_name: str, message_id: str, statuses: set[str], *, deadline: float = 12.0
) -> dict:
    """Poll the route owner's record read until the record's ``delivery_status`` is one of
    ``statuses``; return the record view."""

    async def probe() -> dict | None:
        record = await bridge.get_record(route_name, message_id)
        return record if record.get("delivery_status") in statuses else None

    return await wait_for_async(probe, deadline=deadline, message=f"record {message_id} never reached {statuses}")


async def wait_failed_records(bridge: BridgeHarness, route_name: str, *, deadline: float = 12.0) -> list[dict]:
    """The route's records the route owner's failed-delivery listing lists, once it lists one."""

    async def probe() -> list[dict] | None:
        failed = await bridge.list_failed()
        return [item for item in failed["items"] if item["route_name"] == route_name] or None

    return await wait_for_async(probe, deadline=deadline, message=f"no failed record on route {route_name!r}")


async def drive_status_to_failed(
    bridge: BridgeHarness,
    post_status: Callable[[], Awaitable[Any]],
    outbound_id: str,
    *,
    deadline: float = 15.0,
) -> dict:
    """Post a signed ``failed`` status webhook until the record naming ``outbound_id`` flips
    terminal and surfaces on the route owner's failed listing; return that record view.

    Retried because a status can arrive in the sub-second window before the send's record
    reaches ``provisional``, where the receipt is recorded and settles the record once the send
    completes; the repeat is idempotent once the record has flipped."""

    async def probe() -> dict | None:
        await post_status()
        failed = await bridge.list_failed()
        for item in failed["items"]:
            if any(outbound_id in part["provider_message_ids"] for part in item["sends"]):
                return item
        return None

    return await wait_for_async(probe, deadline=deadline, message=f"outbound {outbound_id!r} never flipped to failed")


# The conversations key families that name or hold a record's ids: the record row, the outbound
# index (provider id -> record), the message-ref lists and the ask index.
SEND_KEY_FAMILIES = ("record:", "outbound:", "message_ref:", "ask_send:")


def redis_keys_naming(
    bridge: BridgeHarness, needles: Iterable[str], *, families: Iterable[str] = SEND_KEY_FAMILIES
) -> dict[str, list[str]]:
    """Every key of the named conversations key families whose name or content carries a needle.

    Scans the ``CONVERSATIONS_PREFIX`` keyspace with a direct client, keeps the keys that start
    with ``{prefix}:{family}`` for one of ``families``, and reads each by type (a string's value,
    a list's items, a set's or sorted set's members, a hash's fields and values), so a hashed key
    that only HOLDS an id (a message-ref list) is found as surely as a key that names it. Answers
    ``{key: [needle, ...]}``, empty when no key carries any needle."""
    import redis

    wanted = [needle for needle in needles if needle]
    prefix = bridge.stack.config.env["CONVERSATIONS_PREFIX"]
    starts = tuple(f"{prefix}:{family}" for family in families)
    client = redis.Redis.from_url(bridge.stack.resources.redis_url, decode_responses=True)
    found: dict[str, list[str]] = {}
    try:
        for key in client.scan_iter(match=f"{prefix}:*", count=500):
            if not key.startswith(starts):
                continue
            kind = client.type(key)
            if kind == "string":
                content = [cast("str | None", client.get(key)) or ""]
            elif kind == "list":
                content = cast("list[str]", client.lrange(key, 0, -1))
            elif kind == "set":
                content = list(cast("set[str]", client.smembers(key)))
            elif kind == "zset":
                content = cast("list[str]", client.zrange(key, 0, -1))
            elif kind == "hash":
                content = [item for pair in cast("dict[str, str]", client.hgetall(key)).items() for item in pair]
            elif kind == "none":
                continue
            else:
                raise AssertionError(f"key {key!r} has a type the scan does not read: {kind!r}")
            text = "\n".join([key, *content])
            hits = [needle for needle in wanted if needle in text]
            if hits:
                found[key] = hits
    finally:
        client.close()
    return found


def tool_text(result: Any) -> str:
    """The full text of an MCP tool result's content blocks. A loud operation/channel
    failure surfaces its stable message substring here on an error result (the exception
    class does not survive MCP serialization); a success result carries the return string."""
    return json.dumps([block.model_dump(mode="json") for block in (result.content or [])])


def default_twilio_identity() -> str:
    """The deployment twilio number a single-route leg binds its route to."""
    return BRIDGE_TWILIO_FROM


def outbound_message(text: str) -> Callable[[str, dict], bool]:
    """Predicate for an outbound chat message carrying ``text`` arriving on a web visitor's stream."""
    return lambda event, data: event == "chat.message" and data["direction"] == "out" and text in data["text"]


async def open_tool_target_web_visitor(
    bridge: BridgeHarness,
    uniq: Callable[[str], str],
    tag: str,
    *,
    reply_expr: str = ".result.answer",
    reply_texts: dict[str, dict[str, str]] | None = None,
) -> tuple[WebChatClient, str]:
    """Create a ``target_kind=tool`` web route onto ``e2e_tool_target_park`` (message → ``marker``
    kwarg; resumed outcome → the ``reply_expr`` reply, ``.result.answer`` by default; the route's
    own ``reply_texts`` when given, English its language)
    and open its chat page as a first-time visitor, returning the door client bound to the session
    the page minted and the route name."""
    identity = uniq(f"{tag}-site").replace("_", "-")
    route_name = uniq(f"{tag}-route").replace("_", "-")
    runs_as = uniq(f"{tag}-exec")
    await bridge.mint_key(user_id=runs_as, scopes=["e2e-all"])
    await bridge.create_tool_channel_route(
        route_name=route_name,
        tool="e2e_tool_target_park",
        runs_as=runs_as,
        channel="web",
        our_identity=identity,
        start_expr="{marker: .message}",
        reply_expr=reply_expr,
        reply_texts=reply_texts,
        locale="en",
    )
    base_url = bridge.stack.origin(bridge.stack.port_b)
    web, page = await WebChatClient.open_page(base_url, identity, store_url=bridge.stack.resources.redis_url)
    assert page.status_code == 200, page.text
    return web, route_name


async def park_tool_target_message(bridge: BridgeHarness, web: WebChatClient, marker: str) -> str:
    """Send ``marker`` into the visitor's conversation, assert the tool turn PARKED SILENTLY (the
    park barrier lands and the transcript holds only the inbound message, no reply), and return
    the parked ``interaction_id``."""
    sent = await web.send(marker)
    assert sent.status_code == 200, sent.text

    # The park barrier: the tool ran to the async park and stashed its interaction id under the
    # marker. For a silent turn (no outbound send, no readable channel id) this side effect is
    # the completion barrier the turn otherwise lacks.
    parked = await wait_decoded_records(bridge.stack, f"tool_target_park:{marker}", deadline=20.0)
    assert len(parked) == 1, f"expected exactly one park record, got {parked!r}"
    interaction_id = parked[0]["interaction_id"]

    # Silent: the parked turn posted nothing back — the transcript holds only the inbound message.
    replayed = await web.frames()
    exchange = [(data["direction"], data["text"]) for event, data in replayed if event == "chat.message"]
    assert [direction for direction, _text in exchange] == ["in"], f"a parked turn must post no reply, saw {exchange!r}"
    assert marker in exchange[0][1]
    return interaction_id
