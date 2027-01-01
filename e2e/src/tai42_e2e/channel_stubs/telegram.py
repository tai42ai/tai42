"""A recording stub of the Telegram Bot API."""

from __future__ import annotations

import itertools
import json
import time
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import FormData, UploadFile

from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.channel_stubs.calls import VendorCalls
from tai42_e2e.channel_stubs.media import MediaBlob, serve_blob
from tai42_e2e.ports import allocate_port
from tai42_e2e.provider_stub import SignedInbound, _install_catch_all


def _telegram_chat_id(raw: Any) -> int:
    """The numeric ``chat.id`` a real Bot API send resolves to.

    Telegram's returned Message objects always carry a numeric ``chat.id`` regardless
    of whether the send addressed a numeric chat id or an ``@username``. A numeric
    recipient echoes back verbatim as an int; a non-numeric ``@username`` resolves to a
    deterministic synthetic numeric id (as the real API would), so the stub never leaks
    a string where the plugin requires an int."""
    text = str(raw)
    if text.lstrip("-").isdigit():
        return int(text)
    return abs(hash(text)) % 1_000_000_000 + 1


def _opens_a_web_app(reply_markup: dict[str, Any] | None) -> bool:
    """Whether a message's inline keyboard holds a ``web_app`` button."""
    rows = (reply_markup or {}).get("inline_keyboard", [])
    return any("web_app" in button for row in rows for button in row)


def _is_private_chat(raw: Any) -> bool:
    """Whether ``raw`` addresses a person's chat with the bot, whose id is the person's own, a positive number.

    A group's, a supergroup's and a channel's id is negative, and an ``@username`` names no person's chat."""
    return str(raw).isdigit()


@dataclass(frozen=True)
class SentFile:
    """One file a send uploaded, as the form part named it."""

    filename: str
    content: bytes
    mime_type: str


def _refusal(code: int, description: str) -> JSONResponse:
    """The Bot API's error object, which it answers under the HTTP status of its ``error_code``."""
    return JSONResponse({"ok": False, "error_code": code, "description": description}, status_code=code)


def _form_fields(form: FormData) -> dict[str, Any]:
    """The text fields of an upload, ``reply_markup`` read back from its JSON."""
    fields: dict[str, Any] = {name: value for name, value in form.items() if isinstance(value, str)}
    if "reply_markup" in fields:
        fields["reply_markup"] = json.loads(fields["reply_markup"])
    return fields


class FakeTelegram:
    """A recording stub of the Telegram Bot API.

    Serves the sends (``sendMessage``, ``sendLocation``, ``sendVenue`` and the multipart
    ``sendPhoto``/``sendDocument``/``sendVideo``/``sendAudio``, each minting a monotonically
    increasing ``message_id`` and returning a Message with the numeric ``chat.id`` the send
    resolved to), ``getFile`` with its bytes, whose fetch ``calls`` names ``downloadFile``, and the
    calls that send no message. A send whose keyboard holds a ``web_app`` button is refused in any
    chat but a private one. ``calls`` holds each under its method name and bot token, with the
    answers a test sets. A path not served answers a loud 500."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self.port = allocate_port()
        self.calls = VendorCalls()
        # The messages Telegram took, whatever their method; an upload's record holds its ``file``.
        self.sent: list[dict[str, Any]] = []
        self.webhooks: list[dict[str, Any]] = []
        # The bots a manager bot manages: a bot's user id -> the token ``getManagedBotToken`` answers.
        self.managed_bots: dict[str, str] = {}
        # The ids of the bots whose settings let them manage others, as ``setMySettings`` left them.
        self.manager_bots: set[str] = set()
        # Per-``file_id`` byte-serving behaviour for the inbound-media ingest suites, keyed by the
        # file_id ``getFile`` resolves; ``_media_served`` counts fetches per file_id so a
        # ``MediaBlob.fail_times`` can serve the transient fault before the healthy redelivery.
        self.media: dict[str, MediaBlob] = {}
        self._media_served: dict[str, int] = {}
        self._ids = itertools.count(1000)
        self._server = ThreadedServer(self._build_app(), host, self.port)

    @property
    def api_base_url(self) -> str:
        """The value ``CHANNEL_TELEGRAM_API_BASE_URL`` points at (the Bot API
        origin the plugin composes ``/bot{token}/{method}`` under)."""
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        self._server.start()

    def stop(self) -> None:
        self._server.stop()

    def reset(self) -> None:
        self.calls.reset()
        self.sent.clear()
        self.webhooks.clear()
        self.managed_bots.clear()
        self.manager_bots.clear()
        self.media.clear()
        self._media_served.clear()

    def sends_matching(self, text: str) -> list[dict[str, Any]]:
        """Recorded sends whose text or caption carries ``text`` — the
        per-spec ``uniq`` filter that keeps an assertion off shared state."""
        return [record for record in self.sent if text in record["text"]]

    def build_inbound(
        self, *, secret: str, chat_id: str, reply_to_message_id: int, text: str, sender_id: str | None = None
    ) -> SignedInbound:
        """A genuine ForceReply update: the secret rides
        ``X-Telegram-Bot-Api-Secret-Token`` (what the door compares constant-time)
        and ``message.reply_to_message.message_id`` carries the delivered id. ``sender_id`` is the
        member of a group who wrote it; omitted, the person the private chat ``chat_id`` is with."""
        message = {
            "from": {"id": int(sender_id or chat_id)},
            "text": text,
            "reply_to_message": {"message_id": reply_to_message_id},
        }
        return self._inbound_update(secret=secret, chat_id=chat_id, message=message)

    def _inbound_update(
        self, *, secret: str, chat_id: str, message: dict[str, Any], update_id: int | None = None
    ) -> SignedInbound:
        """A signed inbound update wrapping ``message`` (its own ``update_id``/``message_id``
        minted unless ``update_id`` is pinned for a redelivery replay)."""
        content = {"message_id": next(self._ids), "chat": {"id": int(chat_id)}, **message}
        return self._signed_update(secret=secret, member="message", content=content, update_id=update_id)

    def _signed_update(
        self, *, secret: str, member: str, content: dict[str, Any], update_id: int | None = None
    ) -> SignedInbound:
        """An update whose one ``member`` is ``content``, under the secret header the door compares.

        Its ``update_id`` is minted unless one is given."""
        uid = update_id if update_id is not None else next(self._ids)
        headers = {"content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": secret}
        return SignedInbound(headers=headers, body=json.dumps({"update_id": uid, member: content}).encode())

    def build_inbound_text(self, *, secret: str, chat_id: str, text: str) -> SignedInbound:
        """A genuine plain text update from ``chat_id`` (an uncorrelated bridge message)."""
        return self._inbound_update(secret=secret, chat_id=chat_id, message={"text": text})

    def build_inbound_photo(
        self,
        *,
        secret: str,
        chat_id: str,
        file_id: str,
        caption: str | None = None,
        file_size: int | None = None,
        update_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> SignedInbound:
        """A genuine inbound PHOTO update: the largest size carries ``file_id``/``file_size``
        (Telegram sends sizes ascending, so the door reads the last), with an optional ``caption``.
        ``update_id`` may be pinned to replay the identical update (a vendor redelivery, deduped per
        ``update_id`` at the accept seam). ``reply_to_message_id`` sends the photo as a reply to
        that message (``message.reply_to_message.message_id``); omitted, it replies to nothing."""
        largest: dict[str, Any] = {"file_id": file_id, "width": 1280, "height": 960}
        if file_size is not None:
            largest["file_size"] = file_size
        message: dict[str, Any] = {"from": {"id": int(chat_id)}, "photo": [{"file_id": f"{file_id}-thumb"}, largest]}
        if caption is not None:
            message["caption"] = caption
        if reply_to_message_id is not None:
            message["reply_to_message"] = {"message_id": reply_to_message_id}
        return self._inbound_update(secret=secret, chat_id=chat_id, message=message, update_id=update_id)

    def build_inbound_document(
        self,
        *,
        secret: str,
        chat_id: str,
        file_id: str,
        mime_type: str,
        file_name: str,
        caption: str | None = None,
        file_size: int | None = None,
        update_id: int | None = None,
    ) -> SignedInbound:
        """A genuine inbound DOCUMENT update: the ``document`` member carries ``file_id``, the
        vendor-declared ``mime_type``/``file_name`` and an optional ``file_size``, with an optional
        ``caption``. A document ingests to the served-attachment ``DOCUMENT`` kind."""
        document: dict[str, Any] = {"file_id": file_id, "mime_type": mime_type, "file_name": file_name}
        if file_size is not None:
            document["file_size"] = file_size
        message: dict[str, Any] = {"from": {"id": int(chat_id)}, "document": document}
        if caption is not None:
            message["caption"] = caption
        return self._inbound_update(secret=secret, chat_id=chat_id, message=message, update_id=update_id)

    def build_callback_query(
        self,
        *,
        secret: str,
        chat_id: str,
        message_id: int,
        data: str,
        keyboard: list[list[dict[str, str]]] | None = None,
        sender_id: str | None = None,
    ) -> SignedInbound:
        """A genuine inline-keyboard tap: a ``callback_query`` update whose ``message`` is the
        message holding the keyboard (``message_id`` in chat ``chat_id``) and whose ``data`` is the
        tapped button's ``callback_data``. ``keyboard`` is that message's ``inline_keyboard`` rows
        (buttons of ``text`` + ``callback_data``) as Telegram echoes them; omitted, the message
        carries no ``reply_markup``. ``sender_id`` is the member of a group who tapped; omitted, the
        person the private chat ``chat_id`` is with."""
        message: dict[str, Any] = {"message_id": message_id, "chat": {"id": int(chat_id)}}
        if keyboard is not None:
            message["reply_markup"] = {"inline_keyboard": keyboard}
        query = {
            "id": f"cbq-{next(self._ids)}",
            "from": {"id": int(sender_id or chat_id)},
            "data": data,
            "message": message,
        }
        return self._signed_update(secret=secret, member="callback_query", content=query)

    def build_message_reaction(
        self,
        *,
        secret: str,
        chat_id: str,
        message_id: int,
        old: list[dict[str, str]],
        new: list[dict[str, str]],
        sender_id: str | None = None,
        update_id: int | None = None,
    ) -> SignedInbound:
        """A genuine change of a person's reactions: a ``message_reaction`` update on the message ``message_id`` of
        chat ``chat_id``. ``old`` and ``new`` are the person's whole lists before and after, each entry a Bot API
        ``ReactionType``. ``sender_id`` is the member of a group who reacted; omitted, the person the private chat
        ``chat_id`` is with. ``update_id`` may be pinned, so the ids made from it are known."""
        reaction = {
            "chat": {"id": int(chat_id)},
            "message_id": message_id,
            "user": {"id": int(sender_id or chat_id)},
            "date": int(time.time()),
            "old_reaction": old,
            "new_reaction": new,
        }
        return self._signed_update(secret=secret, member="message_reaction", content=reaction, update_id=update_id)

    def build_inbound_poll(self, *, secret: str, chat_id: str, update_id: int | None = None) -> SignedInbound:
        """A genuine inbound POLL update — content Telegram recognises that the channel cannot
        map to a turn, so the door replies with the generic refusal + event. ``update_id`` may be
        pinned to replay the identical update (a vendor redelivery)."""
        message = {"from": {"id": int(chat_id)}, "poll": {"id": "poll-1", "question": "?", "options": []}}
        return self._inbound_update(secret=secret, chat_id=chat_id, message=message, update_id=update_id)

    def build_inbound_member(self, *, secret: str, chat_id: str, member: str, value: Any) -> SignedInbound:
        """A genuine inbound update whose message carries ``member`` set to ``value`` and no text."""
        message = {"from": {"id": int(chat_id)}, member: value}
        return self._inbound_update(secret=secret, chat_id=chat_id, message=message)

    def build_manager_start(self, *, secret: str, chat_id: str, ticket: str) -> SignedInbound:
        """A genuine update of the manager bot: the person opened its chat by the link of ``ticket``."""
        return self.build_inbound_text(secret=secret, chat_id=chat_id, text=f"/start {ticket}")

    def build_managed_bot_created(self, *, secret: str, chat_id: str, bot_id: str, username: str) -> SignedInbound:
        """A genuine update of the manager bot: the person created the bot ``bot_id`` in its chat."""
        bot = {"id": int(bot_id), "is_bot": True, "first_name": username, "username": username}
        return self.build_inbound_member(
            secret=secret, chat_id=chat_id, member="managed_bot_created", value={"bot": bot}
        )

    def _sent(self, method: str, token: str, payload: dict[str, Any], *, text: str, **parts: Any) -> JSONResponse:
        """Record one message and answer it as a Message, or refuse a ``web_app`` button outside a private chat.

        A real Message object always carries a ``chat`` with a numeric ``id`` — the authoritative
        chat Telegram resolved the send to, never the raw ``chat_id``."""
        if _opens_a_web_app(payload.get("reply_markup")) and not _is_private_chat(payload.get("chat_id")):
            return _refusal(400, "Bad Request: BUTTON_TYPE_INVALID")
        message_id = next(self._ids)
        chat_id = _telegram_chat_id(payload.get("chat_id"))
        self.sent.append(
            {
                "token": token,
                "chat_id": str(payload.get("chat_id")),
                "text": text,
                "reply_markup": payload.get("reply_markup"),
                "message_id": message_id,
                "result_chat_id": chat_id,
                "method": method,
                **parts,
            }
        )
        return JSONResponse({"ok": True, "result": {"message_id": message_id, "chat": {"id": chat_id}}})

    async def _upload(self, method: str, field: str, token: str, request: Request) -> JSONResponse:
        """Take one file sent as the multipart part ``field``."""
        async with request.form() as form:
            fields = _form_fields(form)
            upload = form.get(field)
            file = (
                SentFile(upload.filename or "", await upload.read(), upload.content_type or "")
                if isinstance(upload, UploadFile)
                else None
            )
        if (answer := self.calls.take(method, token, fields)) is not None:
            return answer
        if file is None:
            return _refusal(400, f"Bad Request: there is no {field} in the request")
        return self._sent(method, token, fields, text=fields.get("caption", ""), file=file)

    def _build_app(self) -> FastAPI:
        app = FastAPI()
        self._serve_sends(app)
        self._serve_bot_calls(app)
        self._serve_files(app)
        _install_catch_all(app, "telegram")
        return app

    def _serve_sends(self, app: FastAPI) -> None:

        @app.post("/bot{token}/sendMessage")
        async def send_message(token: str, request: Request) -> JSONResponse:
            payload = await request.json()
            answer = self.calls.take("sendMessage", token, payload)
            return answer or self._sent("sendMessage", token, payload, text=payload.get("text", ""))

        @app.post("/bot{token}/sendPhoto")
        async def send_photo(token: str, request: Request) -> JSONResponse:
            return await self._upload("sendPhoto", "photo", token, request)

        @app.post("/bot{token}/sendDocument")
        async def send_document(token: str, request: Request) -> JSONResponse:
            return await self._upload("sendDocument", "document", token, request)

        @app.post("/bot{token}/sendVideo")
        async def send_video(token: str, request: Request) -> JSONResponse:
            return await self._upload("sendVideo", "video", token, request)

        @app.post("/bot{token}/sendAudio")
        async def send_audio(token: str, request: Request) -> JSONResponse:
            return await self._upload("sendAudio", "audio", token, request)

        @app.post("/bot{token}/sendLocation")
        async def send_location(token: str, request: Request) -> JSONResponse:
            payload = await request.json()
            pin = {name: payload.get(name) for name in ("latitude", "longitude")}
            answer = self.calls.take("sendLocation", token, payload)
            return answer or self._sent("sendLocation", token, payload, text="", **pin)

        @app.post("/bot{token}/sendVenue")
        async def send_venue(token: str, request: Request) -> JSONResponse:
            payload = await request.json()
            venue = {name: payload.get(name) for name in ("latitude", "longitude", "address")}
            answer = self.calls.take("sendVenue", token, payload)
            return answer or self._sent("sendVenue", token, payload, text=payload.get("title", ""), **venue)

    def _serve_bot_calls(self, app: FastAPI) -> None:
        @app.post("/bot{token}/sendChatAction")
        async def send_chat_action(token: str, request: Request) -> JSONResponse:
            answer = self.calls.take("sendChatAction", token, await request.json())
            return answer or JSONResponse({"ok": True, "result": True})

        @app.post("/bot{token}/answerCallbackQuery")
        async def answer_callback_query(token: str, request: Request) -> JSONResponse:
            payload = await request.json()
            answer = self.calls.take("answerCallbackQuery", token, payload)
            return answer or JSONResponse({"ok": True, "result": True})

        @app.post("/bot{token}/setMessageReaction")
        async def set_message_reaction(token: str, request: Request) -> JSONResponse:
            answer = self.calls.take("setMessageReaction", token, await request.json())
            return answer or JSONResponse({"ok": True, "result": True})

        @app.post("/bot{token}/getMe")
        async def get_me(token: str, request: Request) -> JSONResponse:
            if (answer := self.calls.take("getMe", token, await request.json())) is not None:
                return answer
            # A bot token is ``<bot id>:<secret>``; the real API refuses any other text.
            bot_id, _, secret = token.partition(":")
            if not bot_id.isdigit() or not secret:
                return _refusal(401, "Unauthorized")
            bot = {
                "id": int(bot_id),
                "is_bot": True,
                "first_name": f"Bot {bot_id}",
                "username": f"e2e_{bot_id}_bot",
                "can_manage_bots": bot_id in self.manager_bots,
            }
            return JSONResponse({"ok": True, "result": bot})

        @app.post("/bot{token}/setWebhook")
        async def set_webhook(token: str, request: Request) -> JSONResponse:
            payload = await request.json()
            if (answer := self.calls.take("setWebhook", token, payload)) is not None:
                return answer
            self.webhooks.append({"token": token, **payload})
            return JSONResponse({"ok": True, "result": True})

        @app.post("/bot{token}/deleteWebhook")
        async def delete_webhook(token: str, request: Request) -> JSONResponse:
            answer = self.calls.take("deleteWebhook", token, await request.json())
            return answer or JSONResponse({"ok": True, "result": True})

        @app.post("/bot{token}/setMySettings")
        async def set_my_settings(token: str, request: Request) -> JSONResponse:
            payload = await request.json()
            if (answer := self.calls.take("setMySettings", token, payload)) is not None:
                return answer
            if payload.get("can_manage_bots"):
                self.manager_bots.add(token.partition(":")[0])
            return JSONResponse({"ok": True, "result": True})

        @app.post("/bot{token}/getManagedBotToken")
        async def get_managed_bot_token(token: str, request: Request) -> JSONResponse:
            payload = await request.json()
            if (answer := self.calls.take("getManagedBotToken", token, payload)) is not None:
                return answer
            managed = self.managed_bots.get(str(payload.get("user_id")))
            if managed is None:
                return _refusal(400, "Bad Request: the bot is not managed by this bot")
            return JSONResponse({"ok": True, "result": managed})

    def _serve_files(self, app: FastAPI) -> None:
        @app.post("/bot{token}/getFile")
        async def get_file(token: str, request: Request) -> JSONResponse:
            # Resolve a ``file_id`` to a temporary ``file_path``; the plugin then streams the bytes
            # from ``/file/bot{token}/{file_path}``. The stub keys the path on the file_id itself so
            # the byte handler can find the configured blob.
            payload = await request.json()
            file_id = str(payload.get("file_id"))
            answer = self.calls.take("getFile", token, payload)
            return answer or JSONResponse({"ok": True, "result": {"file_id": file_id, "file_path": file_id}})

        @app.get("/file/bot{token}/{file_path:path}")
        async def download_file(token: str, file_path: str) -> Response:
            # The file_path IS the file_id (see ``getFile``); serve the configured bytes for it.
            if (answer := self.calls.take("downloadFile", token, {"file_path": file_path})) is not None:
                return answer
            blob = self.media.get(file_path)
            if blob is None:
                return Response(status_code=404)
            return serve_blob(blob, self._media_served, file_path)
