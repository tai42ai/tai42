"""A recording stub of the Meta WhatsApp (Graph) API."""

from __future__ import annotations

import base64
import hashlib
import hmac
import itertools
import json
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.channel_stubs.calls import VendorCalls, bearer_token
from tai42_e2e.channel_stubs.media import MediaBlob, serve_blob
from tai42_e2e.channel_stubs.receipts import AutoReceipts
from tai42_e2e.ports import allocate_port
from tai42_e2e.provider_stub import SignedInbound, _install_catch_all


@dataclass(frozen=True)
class FlowExchange:
    """One encrypted Flow data-endpoint request: the signed body to POST, and the key + IV its reply decrypts with."""

    inbound: SignedInbound
    aes_key: bytes
    iv: bytes


def _meta_timestamp(seconds: int | None) -> str:
    """A WhatsApp message's ``timestamp`` as Meta sends it: epoch seconds as a digit string."""
    return str(seconds if seconds is not None else int(time.time()))


def _set_sender(message: dict[str, Any], wa_id: str | None, user_id: str | None) -> None:
    """Name the sender of ``message`` by their number, by Meta's own id of them, or by both."""
    if wa_id is not None:
        message["from"] = wa_id
    if user_id is not None:
        message["from_user_id"] = user_id


def _set_reply_context(message: dict[str, Any], phone_number_id: str, context_id: str | None) -> None:
    """Make ``message`` a reply to ``context_id`` the way Meta relays one: a ``context`` naming the
    quoted wamid and the business number it came from. ``None`` leaves the message unquoting."""
    if context_id is not None:
        message["context"] = {"from": phone_number_id, "id": context_id}


#: The templates one page of a messaging account's list holds.
TEMPLATES_PER_PAGE = 2


def _echoed_contact(payload: dict[str, Any], respelled: dict[str, str]) -> dict[str, str]:
    """The person a send went to as Meta echoes them: a number by its digits as ``wa_id``, or by the spelling
    ``respelled`` holds for them, else the vendor's id of them as ``user_id``. A send naming both goes to the
    number."""
    if "to" in payload:
        to = str(payload["to"])
        digits = "".join(char for char in to if char.isdigit())
        return {"input": to, "wa_id": respelled.get(digits, digits)}
    recipient = str(payload["recipient"])
    return {"input": recipient, "user_id": recipient}


class FakeWhatsApp:
    """A recording stub of the Meta WhatsApp (Graph) API.

    Serves ``POST /{phone_number_id}/messages`` (minting a ``wamid`` for EVERY message
    type — text, interactive buttons/list/flow, image, template — and recording the full
    JSON ``payload`` alongside the plain-text ``body``), recording the ``phone_number_id``
    the bridge sent FROM. It also serves the three Flow-lifecycle graph endpoints a form
    delivery hits when its Flow is uncached — ``GET /{waba_id}/flows`` (one page listing
    every recorded flow of that WABA, ``PUBLISHED`` once published, else ``DRAFT``),
    ``POST /{waba_id}/flows`` (minting a flow id, recorded in ``flows``) and
    ``POST /{flow_id}/publish`` (recorded in ``published_flows``) — and the Flow encryption
    key registration ``POST /{phone_number_id}/whatsapp_business_encryption`` (recorded in
    ``public_keys``, answered ``{"success": true}``). The calls a number is connected with are
    the code's exchange ``GET /oauth/access_token``, the number read ``GET /{phone_number_id}``
    with ``fields``, ``POST /{waba_id}/subscribed_apps`` and ``POST /{phone_number_id}/register``;
    every one answers for any number and any messaging account. A messaging account's templates are
    registered, listed page by page and deleted at ``/{waba_id}/message_templates``. An inbound media is read at
    ``GET /{media_id}`` and downloaded at the address that answers, by the token of the number it came to alone: the
    one the number was last registered with. Any other path answers a loud 500.
    ``calls`` holds the sends (``messages``), the connecting calls (``exchange``, ``number``,
    ``subscribed_apps``, ``register``), the key's registration
    (``whatsapp_business_encryption``), the Flow calls (``list_flows``, ``create_flow``, ``publish_flow``), the
    templates' (``list_templates``, ``create_template``, ``delete_template``) and the media's (``media``,
    ``media_download``) under the access token each carried, the exchange under its
    code, with the answers a test sets. The builders synthesize the requests aimed at the SUT's own
    ``/api/channels/whatsapp/inbound`` door: the GET verify handshake, a genuinely
    X-Hub-Signature-256-signed inbound text message, a reaction, an interactive button/list reply, a
    completed-Flow ``nfm_reply``, a signed status webhook, one post batching several of these
    (:meth:`build_batch`), and an encrypted Flow data-endpoint request (:meth:`build_flow_exchange`)
    whose reply :meth:`decrypt_flow_response` reads, and a messaging account's ``account_update`` event.
    Once ``receipts.door`` is set, each accepted ``/messages`` send but a reaction is followed by a
    signed ``delivered`` status for its wamid (:class:`AutoReceipts`)."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self.port = allocate_port()
        self.calls = VendorCalls()
        self.sent: list[dict[str, Any]] = []
        # What a number's read answers in place of its defaults, by phone number id.
        self.numbers: dict[str, dict[str, Any]] = {}
        # The spelling Meta answers for a number a send names, by the digits sent.
        self.respelled: dict[str, str] = {}
        # The seconds the token handed out for a code lives, by code; a code of none names no expiry.
        self.token_lifetimes: dict[str, int] = {}
        # The message templates held, by messaging account and in the order registered.
        self.templates: dict[str, list[dict[str, Any]]] = {}
        # The codes exchanged: ``{client_id, client_secret, code, access_token}``, the last the token handed out.
        self.exchanges: list[dict[str, Any]] = []
        # The messaging accounts subscribed: ``{token, waba_id}`` per call, with the ``override_callback_uri`` and
        # ``verify_token`` of one that names them.
        self.subscriptions: list[dict[str, Any]] = []
        # The numbers registered: ``{token, phone_number_id, pin}`` per call.
        self.registrations: list[dict[str, Any]] = []
        # The Flows created / published on the form-delivery path (Flow uncached):
        # ``flows`` records each create's ``{waba_id, name, flow_json, endpoint_uri, id}``,
        # ``published_flows`` the ids the publish step confirmed. The flow list serves both.
        self.flows: list[dict[str, Any]] = []
        self.published_flows: list[str] = []
        # The business public keys registered for a sending number:
        # ``{token, phone_number_id, business_public_key}`` per call.
        self.public_keys: list[dict[str, Any]] = []
        # Per-``media_id`` inbound-media config for the ingest suites. ``media_meta`` holds the
        # metadata GET response (``mime_type``/``sha256``/``file_size`` and an optional non-200
        # ``status`` for a permanent miss); ``media`` holds the lookaside byte blob.
        # ``_media_served`` counts lookaside fetches for ``MediaBlob.fail_times``.
        self.media_meta: dict[str, dict[str, Any]] = {}
        self.media: dict[str, MediaBlob] = {}
        self._media_served: dict[str, int] = {}
        # The number each inbound media came to, and the token each number was last registered with. A stack's
        # accounts stay connected from one test to the next, so a reset keeps the tokens.
        self._media_numbers: dict[str, str] = {}
        self._number_tokens: dict[str, str] = {}
        self.receipts = AutoReceipts()
        self._wamids = itertools.count(1)
        self._flow_ids = itertools.count(1)
        self._template_ids = itertools.count(1)
        self._server = ThreadedServer(self._build_app(), host, self.port)

    @property
    def api_base_url(self) -> str:
        """The value ``CHANNEL_WHATSAPP_API_BASE_URL`` points at (the plugin
        addresses ``{api_base_url}/{phone_number_id}/messages``)."""
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        self._server.start()

    def stop(self) -> None:
        self._server.stop()

    def reset(self) -> None:
        self.calls.reset()
        self.sent.clear()
        self.numbers.clear()
        self.respelled.clear()
        self.token_lifetimes.clear()
        self.templates.clear()
        self.exchanges.clear()
        self.subscriptions.clear()
        self.registrations.clear()
        self.flows.clear()
        self.published_flows.clear()
        self.public_keys.clear()
        self.media_meta.clear()
        self.media.clear()
        self._media_served.clear()
        self._media_numbers.clear()
        self.receipts.reset()

    def sends_matching(self, text: str) -> list[dict[str, Any]]:
        return [record for record in self.sent if text in record["body"]]

    def payloads_matching(self, marker: str) -> list[dict[str, Any]]:
        """Recorded sends whose full JSON ``payload`` carries ``marker`` anywhere — the
        match for a send with no plain-text ``body`` (a template's named content, an
        image link/caption) that ``sends_matching`` (body-only) cannot see."""
        return [record for record in self.sent if marker in json.dumps(record["payload"])]

    def _mint_wamid(self) -> str:
        return f"wamid.{next(self._wamids):08d}"

    @staticmethod
    def _record_body(payload: dict[str, Any]) -> str:
        """The human-readable body text of a send whatever its type — a text body, an
        interactive message's body text, or an image caption — so a text-marker match
        (``sends_matching``) finds the send regardless of the native shape a select ask
        or a media send took. A template send carries no freeform body (its content is
        the named template); match those on ``payloads_matching`` instead."""
        kind = payload.get("type")
        if kind == "text":
            return str((payload.get("text") or {}).get("body", ""))
        if kind == "interactive":
            return str((payload.get("interactive") or {}).get("body", {}).get("text", ""))
        if kind == "image":
            return str((payload.get("image") or {}).get("caption") or "")
        return ""

    def verify_params(self, *, verify_token: str, challenge: str, mode: str = "subscribe") -> dict[str, str]:
        """The query params for Meta's GET subscription handshake against the SUT door —
        the door echoes ``hub.challenge`` iff ``hub.verify_token`` matches."""
        return {"hub.mode": mode, "hub.verify_token": verify_token, "hub.challenge": challenge}

    def build_inbound(
        self,
        *,
        app_secret: str,
        phone_number_id: str,
        wa_id: str | None = None,
        text: str,
        wamid: str | None = None,
        timestamp: int | None = None,
        valid: bool = True,
        context_id: str | None = None,
        from_user_id: str | None = None,
    ) -> SignedInbound:
        """A genuine uncorrelated inbound text message: the batched webhook value carries
        ``metadata.phone_number_id`` (the identity we are texted at) and one text message
        FROM ``wa_id``, signed X-Hub-Signature-256 over the RAW body under the app secret.
        ``valid=False`` signs under the WRONG secret (the fail-closed negative). A pinned
        ``wamid`` lets a replay POST the identical body. ``timestamp`` is the message's Meta
        ``timestamp`` in epoch seconds (now when omitted). ``context_id`` makes it a reply to
        that wamid (Meta's ``context.id``); omitted, it replies to nothing.
        ``from_user_id`` is Meta's own id of the sender; given without ``wa_id``, it is the
        message of a person who withholds their number."""
        message_id = wamid if wamid is not None else self._mint_wamid()
        message: dict[str, Any] = {
            "id": message_id,
            "timestamp": _meta_timestamp(timestamp),
            "type": "text",
            "text": {"body": text},
        }
        _set_sender(message, wa_id, from_user_id)
        _set_reply_context(message, phone_number_id, context_id)
        value = {"metadata": {"phone_number_id": phone_number_id}, "messages": [message]}
        return self._sign_batch(value, app_secret=app_secret, valid=valid)

    def build_inbound_reaction(
        self,
        *,
        app_secret: str,
        phone_number_id: str,
        wa_id: str | None = None,
        message_id: str,
        emoji: str | None,
        wamid: str | None = None,
        from_user_id: str | None = None,
    ) -> SignedInbound:
        """A genuine inbound REACTION: ``emoji`` put on the message whose wamid is ``message_id``, or, with
        ``emoji`` ``None``, the sender's emoji taken off it, which Meta tells by leaving the ``emoji`` key out.
        Signed like ``build_inbound``; a pinned ``wamid``, the reaction's own id, replays it. ``wa_id`` and
        ``from_user_id`` name the sender as in ``build_inbound``."""
        reaction = {"message_id": message_id}
        if emoji is not None:
            reaction["emoji"] = emoji
        message: dict[str, Any] = {
            "id": wamid if wamid is not None else self._mint_wamid(),
            "timestamp": _meta_timestamp(None),
            "type": "reaction",
            "reaction": reaction,
        }
        _set_sender(message, wa_id, from_user_id)
        value = {"metadata": {"phone_number_id": phone_number_id}, "messages": [message]}
        return self._sign_batch(value, app_secret=app_secret, valid=True)

    def build_inbound_image(
        self,
        *,
        app_secret: str,
        phone_number_id: str,
        wa_id: str,
        media_id: str,
        mime_type: str = "image/jpeg",
        caption: str | None = None,
        sha256: str | None = None,
        wamid: str | None = None,
        valid: bool = True,
    ) -> SignedInbound:
        """A genuine inbound IMAGE message: the media object carries the Graph ``id``
        (``media_id``), ``mime_type`` and an optional ``caption``/``sha256``. Signed
        X-Hub-Signature-256 like ``build_inbound``; a pinned ``wamid`` lets a replay POST the
        identical body (a vendor redelivery, deduped per ``wamid`` at the door). The media is then served to
        the token of ``phone_number_id``."""
        self._media_numbers[media_id] = phone_number_id
        message_id = wamid if wamid is not None else self._mint_wamid()
        image: dict[str, Any] = {"id": media_id, "mime_type": mime_type}
        if caption is not None:
            image["caption"] = caption
        if sha256 is not None:
            image["sha256"] = sha256
        value = {
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {
                    "id": message_id,
                    "from": wa_id,
                    "timestamp": _meta_timestamp(None),
                    "type": "image",
                    "image": image,
                }
            ],
        }
        return self._sign_batch(value, app_secret=app_secret, valid=valid)

    def build_inbound_error(
        self,
        *,
        app_secret: str,
        phone_number_id: str,
        wa_id: str | None = None,
        code: int,
        title: str,
        wamid: str | None = None,
        valid: bool = True,
        from_user_id: str | None = None,
    ) -> SignedInbound:
        """A genuine inbound ERROR notice: a message carrying an ``errors`` array
        ``[{"code", "title"}]`` and no type. ``code == 131051`` ("Unsupported message type") names
        participant content the channel cannot receive → the generic refusal + event; other codes
        stay operator-log-only. Signed like ``build_inbound``; a pinned ``wamid`` replays it. ``wa_id`` and
        ``from_user_id`` name the sender as in ``build_inbound``."""
        message: dict[str, Any] = {
            "id": wamid if wamid is not None else self._mint_wamid(),
            "timestamp": _meta_timestamp(None),
            "errors": [{"code": code, "title": title}],
        }
        _set_sender(message, wa_id, from_user_id)
        value = {"metadata": {"phone_number_id": phone_number_id}, "messages": [message]}
        return self._sign_batch(value, app_secret=app_secret, valid=valid)

    def build_interactive_reply(
        self,
        *,
        app_secret: str,
        phone_number_id: str,
        wa_id: str,
        reply_kind: str,
        reply_id: str,
        title: str,
        wamid: str | None = None,
        valid: bool = True,
    ) -> SignedInbound:
        """A genuine interactive-reply inbound: a tapped reply button
        (``reply_kind="button_reply"``) or a picked list row (``"list_reply"``). The
        reply's ``id`` is the question-bound id the outbound carried
        (``{interaction_id}:{index}``) and ``title`` the option's visible label — both
        echoed exactly as Meta relays a tap. Signed X-Hub-Signature-256 like
        ``build_inbound``; ``valid=False`` signs under the WRONG secret."""
        message_id = wamid if wamid is not None else self._mint_wamid()
        value = {
            "metadata": {"phone_number_id": phone_number_id},
            "messages": [
                {
                    "id": message_id,
                    "from": wa_id,
                    "timestamp": _meta_timestamp(None),
                    "type": "interactive",
                    "interactive": {"type": reply_kind, reply_kind: {"id": reply_id, "title": title}},
                }
            ],
        }
        return self._sign_batch(value, app_secret=app_secret, valid=valid)

    def build_nfm_reply(
        self,
        *,
        app_secret: str,
        phone_number_id: str,
        wa_id: str,
        response: dict[str, Any],
        wamid: str | None = None,
        valid: bool = True,
        context_id: str | None = None,
        response_json: str | None = None,
    ) -> SignedInbound:
        """A genuine completed-Flow reply: Meta relays the filled form as an
        ``nfm_reply`` whose ``response_json`` is the form values (Flow number inputs
        arrive as strings) as a JSON STRING, carrying the ``flow_token`` the send set
        (the pending ask's ``interaction_id``). Signed X-Hub-Signature-256 like
        ``build_inbound``; ``valid=False`` signs under the WRONG secret. ``context_id``
        names the Flow message the reply answers (Meta's ``context.id``); omitted, the
        reply carries no context. ``response_json`` sets that string verbatim in place of
        the encoded ``response``."""
        message_id = wamid if wamid is not None else self._mint_wamid()
        encoded = json.dumps(response) if response_json is None else response_json
        message: dict[str, Any] = {
            "id": message_id,
            "from": wa_id,
            "timestamp": _meta_timestamp(None),
            "type": "interactive",
            "interactive": {"type": "nfm_reply", "nfm_reply": {"response_json": encoded}},
        }
        _set_reply_context(message, phone_number_id, context_id)
        value = {"metadata": {"phone_number_id": phone_number_id}, "messages": [message]}
        return self._sign_batch(value, app_secret=app_secret, valid=valid)

    def build_status(
        self,
        *,
        app_secret: str,
        phone_number_id: str,
        wamid: str,
        status: str,
        recipient_id: str | None = None,
        recipient_user_id: str | None = None,
        valid: bool = True,
    ) -> SignedInbound:
        """A genuine delivery-status webhook naming an outbound ``wamid`` — ``status`` is
        Meta's vocabulary (``sent``/``delivered``/``failed``/``read``). Signed like an
        inbound; ``valid=False`` signs under the WRONG secret. ``recipient_id`` is the number the
        message went to, ``recipient_user_id`` Meta's own id of a person it went to by that id."""
        entry = {"id": wamid, "status": status}
        if recipient_id is not None:
            entry["recipient_id"] = recipient_id
        if recipient_user_id is not None:
            entry["recipient_user_id"] = recipient_user_id
        value = {"metadata": {"phone_number_id": phone_number_id}, "statuses": [entry]}
        return self._sign_batch(value, app_secret=app_secret, valid=valid)

    def build_batch(self, accounts: Sequence[Sequence[SignedInbound]], *, app_secret: str) -> SignedInbound:
        """One post carrying what several would: each of ``accounts`` is the message and status posts of one
        messaging account, built by the builders above. An account is an entry, each number of it a change
        whose one value holds that number's messages and statuses in the order given."""
        entries: list[dict[str, Any]] = []
        for posts in accounts:
            values: dict[str, dict[str, Any]] = {}
            for post in posts:
                (entry,) = json.loads(post.body)["entry"]
                (change,) = entry["changes"]
                number = change["value"]["metadata"]["phone_number_id"]
                held = values.setdefault(number, {"metadata": change["value"]["metadata"]})
                for kind in ("messages", "statuses"):
                    if kind in change["value"]:
                        held.setdefault(kind, []).extend(change["value"][kind])
            entries.append({"changes": [{"field": "messages", "value": value} for value in values.values()]})
        return self._sign_entries(entries, app_secret=app_secret, valid=True)

    def build_account_update(
        self, *, app_secret: str, waba_id: str, value: dict[str, Any], valid: bool = True
    ) -> SignedInbound:
        """A genuine ``account_update`` webhook under the entry of the messaging account
        ``waba_id``, ``value`` its event. Signed like an inbound; ``valid=False`` signs under the
        WRONG secret."""
        return self._sign_batch(value, app_secret=app_secret, valid=valid, field="account_update", entry_id=waba_id)

    def build_flow_exchange(
        self, *, app_secret: str, private_key_pem: str, payload: dict[str, Any], valid: bool = True
    ) -> FlowExchange:
        """A Flow data-endpoint request encrypted exactly as Meta encrypts it, signed like a webhook.

        A fresh AES-128 key and 16-byte IV encrypt ``payload`` (AES-GCM); the key is wrapped with
        the business key's PUBLIC half (RSA-OAEP, SHA-256) into Meta's three-field envelope, and the
        raw body is signed X-Hub-Signature-256 (``valid=False`` signs under the WRONG secret). The
        returned key and IV decrypt the endpoint's reply (:meth:`decrypt_flow_response`).
        """
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        private_key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
        assert isinstance(private_key, rsa.RSAPrivateKey), "the Flow business key must be an RSA key"
        aes_key = os.urandom(16)
        iv = os.urandom(16)
        wrapped = private_key.public_key().encrypt(
            aes_key, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
        )
        envelope = {
            "encrypted_aes_key": base64.b64encode(wrapped).decode(),
            "initial_vector": base64.b64encode(iv).decode(),
            "encrypted_flow_data": base64.b64encode(
                AESGCM(aes_key).encrypt(iv, json.dumps(payload).encode(), None)
            ).decode(),
        }
        body = json.dumps(envelope).encode()
        key = app_secret if valid else app_secret + "-tampered"
        digest = hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers = {"content-type": "application/json", "X-Hub-Signature-256": f"sha256={digest}"}
        return FlowExchange(inbound=SignedInbound(headers=headers, body=body), aes_key=aes_key, iv=iv)

    @staticmethod
    def decrypt_flow_response(body: bytes, exchange: FlowExchange) -> dict[str, Any]:
        """The data endpoint's reply decrypted as Meta decrypts it: the request's AES key, the bit-flipped IV."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        flipped = bytes(byte ^ 0xFF for byte in exchange.iv)
        return json.loads(AESGCM(exchange.aes_key).decrypt(flipped, base64.b64decode(body), None))

    def _sign_batch(
        self,
        value: dict[str, Any],
        *,
        app_secret: str,
        valid: bool,
        field: str = "messages",
        entry_id: str | None = None,
    ) -> SignedInbound:
        entry: dict[str, Any] = {"changes": [{"field": field, "value": value}]}
        if entry_id is not None:
            entry["id"] = entry_id
        return self._sign_entries([entry], app_secret=app_secret, valid=valid)

    @staticmethod
    def _sign_entries(entries: list[dict[str, Any]], *, app_secret: str, valid: bool) -> SignedInbound:
        body = json.dumps({"object": "whatsapp_business_account", "entry": entries}).encode()
        key = app_secret if valid else app_secret + "-tampered"
        digest = hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers = {"content-type": "application/json", "X-Hub-Signature-256": f"sha256={digest}"}
        return SignedInbound(headers=headers, body=body)

    def _build_app(self) -> FastAPI:
        app = FastAPI()
        self._serve_messages(app)
        self._serve_connecting(app)
        self._serve_flows(app)
        self._serve_templates(app)
        self._serve_reads(app)
        _install_catch_all(app, "whatsapp")
        return app

    def _serve_messages(self, app: FastAPI) -> None:
        @app.post("/{phone_number_id}/messages")
        async def create_message(phone_number_id: str, request: Request) -> JSONResponse:
            payload = await request.json()
            token = bearer_token(request)
            asked = {"phone_number_id": phone_number_id, **payload}
            if (answer := self.calls.take("messages", token, asked)) is not None:
                return answer
            if "to" not in payload and "recipient" not in payload:
                # A mark-read (``status`` + ``message_id``) is not a message: it is minted no id and gets no receipt.
                return JSONResponse({"success": True})
            wamid = self._mint_wamid()
            body = self._record_body(payload)
            self.sent.append(
                {
                    "token": token,
                    "phone_number_id": phone_number_id,
                    "to": payload.get("to"),
                    "recipient": payload.get("recipient"),
                    "type": payload.get("type"),
                    "body": body,
                    "payload": payload,
                    "wamid": wamid,
                    # Wall-clock arrival, so a test can measure the gap between two sends.
                    "received_at": time.time(),
                }
            )
            contact = _echoed_contact(payload, self.respelled)
            accepted = {"messaging_product": "whatsapp", "contacts": [contact], "messages": [{"id": wamid}]}
            # Meta reports a reaction ``sent`` alone, never ``delivered``.
            door = None if payload.get("type") == "reaction" else self.receipts.due(body)
            if door is None:
                return JSONResponse(accepted)
            status = self.build_status(
                app_secret=door.secret,
                phone_number_id=phone_number_id,
                wamid=wamid,
                status="delivered",
                recipient_id=contact.get("wa_id"),
                recipient_user_id=contact.get("user_id"),
            )
            return JSONResponse(accepted, background=BackgroundTask(self.receipts.post, door.url, status, wamid))

    def _serve_connecting(self, app: FastAPI) -> None:
        @app.get("/oauth/access_token")
        async def exchange_code(client_id: str, client_secret: str, code: str) -> JSONResponse:
            asked = {"client_id": client_id, "client_secret": client_secret, "code": code}
            if (answer := self.calls.take("exchange", code, asked)) is not None:
                return answer
            access_token = f"token-of-{code}"
            self.exchanges.append({**asked, "access_token": access_token})
            granted: dict[str, Any] = {"access_token": access_token, "token_type": "bearer"}
            if code in self.token_lifetimes:
                granted["expires_in"] = self.token_lifetimes[code]
            return JSONResponse(granted)

        @app.post("/{waba_id}/subscribed_apps")
        async def subscribe_app(waba_id: str, request: Request) -> JSONResponse:
            # A subscription to the app's own callback address carries no body.
            override = await request.json() if await request.body() else {}
            token, asked = bearer_token(request), {"waba_id": waba_id, **override}
            if (answer := self.calls.take("subscribed_apps", token, asked)) is not None:
                return answer
            self.subscriptions.append({"token": token, **asked})
            return JSONResponse({"success": True})

        @app.post("/{phone_number_id}/register")
        async def register_number(phone_number_id: str, request: Request) -> JSONResponse:
            token, payload = bearer_token(request), await request.json()
            asked = {"phone_number_id": phone_number_id, "pin": payload.get("pin")}
            if (answer := self.calls.take("register", token, asked)) is not None:
                return answer
            self.registrations.append({"token": token, **asked})
            self._number_tokens[phone_number_id] = token
            return JSONResponse({"success": True})

        @app.post("/{phone_number_id}/whatsapp_business_encryption")
        async def set_business_public_key(phone_number_id: str, request: Request) -> JSONResponse:
            token, payload = bearer_token(request), await request.json()
            asked = {
                "phone_number_id": phone_number_id,
                "business_public_key": payload.get("business_public_key"),
            }
            if (answer := self.calls.take("whatsapp_business_encryption", token, asked)) is not None:
                return answer
            self.public_keys.append({"token": token, **asked})
            return JSONResponse({"success": True})

    def _serve_flows(self, app: FastAPI) -> None:
        @app.get("/{waba_id}/flows")
        async def list_flows(waba_id: str, request: Request) -> JSONResponse:
            if (answer := self.calls.take("list_flows", bearer_token(request), {"waba_id": waba_id})) is not None:
                return answer
            # Meta's List Flows answer as one last page (no ``paging.next``).
            data = [
                {
                    "id": flow["id"],
                    "name": flow["name"],
                    "status": "PUBLISHED" if flow["id"] in self.published_flows else "DRAFT",
                    "categories": ["OTHER"],
                    "validation_errors": [],
                }
                for flow in self.flows
                if flow["waba_id"] == waba_id
            ]
            cursors = {"before": "cursor-first", "after": "cursor-last"} if data else {}
            return JSONResponse({"data": data, "paging": {"cursors": cursors}})

        @app.post("/{waba_id}/flows")
        async def create_flow(waba_id: str, request: Request) -> JSONResponse:
            payload = await request.json()
            asked = {"waba_id": waba_id, "name": payload.get("name")}
            if (answer := self.calls.take("create_flow", bearer_token(request), asked)) is not None:
                return answer
            flow_id = f"flow_{next(self._flow_ids):08d}"
            self.flows.append(
                {
                    "waba_id": waba_id,
                    "name": payload.get("name"),
                    "flow_json": payload.get("flow_json"),
                    "endpoint_uri": payload.get("endpoint_uri"),
                    "id": flow_id,
                }
            )
            return JSONResponse({"id": flow_id})

        @app.post("/{flow_id}/publish")
        async def publish_flow(flow_id: str, request: Request) -> JSONResponse:
            if (answer := self.calls.take("publish_flow", bearer_token(request), {"flow_id": flow_id})) is not None:
                return answer
            self.published_flows.append(flow_id)
            return JSONResponse({"success": True})

    def _serve_templates(self, app: FastAPI) -> None:
        @app.get("/{waba_id}/message_templates")
        async def list_templates(waba_id: str, request: Request, after: int = 0) -> JSONResponse:
            asked = {"waba_id": waba_id, "after": after}
            if (answer := self.calls.take("list_templates", bearer_token(request), asked)) is not None:
                return answer
            held, end = self.templates.get(waba_id, []), after + TEMPLATES_PER_PAGE
            page: dict[str, Any] = {"data": held[after:end]}
            if end < len(held):
                page["paging"] = {"next": f"{self.api_base_url}/{waba_id}/message_templates?after={end}"}
            return JSONResponse(page)

        @app.post("/{waba_id}/message_templates")
        async def create_template(waba_id: str, request: Request) -> JSONResponse:
            template = await request.json()
            if (
                answer := self.calls.take("create_template", bearer_token(request), {"waba_id": waba_id, **template})
            ) is not None:
                return answer
            created = {"id": f"template_{next(self._template_ids):08d}", "status": "PENDING"}
            self.templates.setdefault(waba_id, []).append({**template, **created})
            return JSONResponse({**created, "category": template["category"]})

        @app.delete("/{waba_id}/message_templates")
        async def delete_template(waba_id: str, name: str, request: Request) -> JSONResponse:
            asked = {"waba_id": waba_id, "name": name}
            if (answer := self.calls.take("delete_template", bearer_token(request), asked)) is not None:
                return answer
            held = self.templates.get(waba_id, [])
            self.templates[waba_id] = [template for template in held if template["name"] != name]
            return JSONResponse({"success": True})

    def _serve_reads(self, app: FastAPI) -> None:
        @app.get("/lookaside/{media_id}")
        async def lookaside(media_id: str, request: Request) -> Response:
            # The short-lived lookaside URL the metadata GET handed back.
            token = bearer_token(request)
            if (answer := self.calls.take("media_download", token, {"media_id": media_id})) is not None:
                return answer
            if not self._reads_media(token, media_id):
                return Response(status_code=401)
            blob = self.media.get(media_id)
            if blob is None:
                return Response(status_code=404)
            return serve_blob(blob, self._media_served, media_id)

        @app.get("/{node_id}")
        async def read_node(node_id: str, request: Request) -> Response:
            # Meta reads every object at its id: a media object configured in ``media_meta`` as its
            # metadata, else, asked with ``fields``, a phone number.
            token = bearer_token(request)
            if not token:
                return Response(status_code=401)
            meta = self.media_meta.get(node_id)
            if meta is not None:
                if (answer := self.calls.take("media", token, {"media_id": node_id})) is not None:
                    return answer
                if not self._reads_media(token, node_id):
                    return Response(status_code=401)
                return self._media_metadata(node_id, meta)
            fields = request.query_params.get("fields")
            if fields is None:
                return Response(status_code=404)
            asked = {"phone_number_id": node_id, "fields": fields}
            answer = self.calls.take("number", token, asked)
            return answer or JSONResponse(self._number(node_id, fields.split(",")))

    def _reads_media(self, token: str, media_id: str) -> bool:
        """Whether ``token`` is the one of the number ``media_id`` came to."""
        number = self._media_numbers.get(media_id)
        return number is not None and self._number_tokens.get(number) == token

    def _number(self, phone_number_id: str, fields: list[str]) -> dict[str, Any]:
        """The ``fields`` of a number's read, its ``id`` always among them; one held as ``None`` is left out."""
        number = {
            "id": phone_number_id,
            "display_phone_number": f"+{phone_number_id}",
            "is_on_biz_app": False,
            **self.numbers.get(phone_number_id, {}),
        }
        return {name: value for name, value in number.items() if value is not None and name in {"id", *fields}}

    def _media_metadata(self, media_id: str, meta: dict[str, Any]) -> Response:
        """Meta's media metadata: a short-lived lookaside ``url`` on THIS origin plus the declared
        ``mime_type``/``sha256``/``file_size``. A configured non-200 ``status`` (an unknown/expired
        media) is a permanent miss."""
        status = int(meta.get("status", 200))
        if status != 200:
            return Response(status_code=status)
        result: dict[str, Any] = {"id": media_id, "url": f"{self.api_base_url}/lookaside/{media_id}"}
        for key in ("mime_type", "sha256", "file_size"):
            if meta.get(key) is not None:
                result[key] = meta[key]
        return JSONResponse(result)
