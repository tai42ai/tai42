"""A recording stub of the Slack Web + Events API."""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import time
import uuid
from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from tai42_e2e._threaded import ThreadedServer
from tai42_e2e.channel_stubs.calls import VendorCalls, bearer_token
from tai42_e2e.channel_stubs.media import MediaBlob, serve_blob
from tai42_e2e.ports import allocate_port
from tai42_e2e.provider_stub import SignedInbound, _install_catch_all

# The default Slack sender id a synthesized event carries — a real Slack message/file_share event
# always names the participant in the top-level ``user`` (the channel reads it for the media
# origin). Distinct from the bot's own user id so a synthesized event is never taken as a self-echo.
SLACK_PARTICIPANT_USER = "U0PARTICIPANT"

# The workspace every bot token is installed in, and its bot, unless ``FakeSlack.workspaces`` names another.
SLACK_TEAM = "T0WORKSPACE"
SLACK_BOT_USER = "U0BOT"
_DEFAULT_WORKSPACE = {"team_id": SLACK_TEAM, "team": "Acme", "user_id": SLACK_BOT_USER}


def _signed(body: bytes, *, content_type: str, signing_secret: str, valid: bool) -> SignedInbound:
    """``body`` under Slack's v0 HMAC over ``v0:{ts}:{body}``; ``valid=False`` signs under the WRONG secret."""
    timestamp = str(int(time.time()))
    key = signing_secret if valid else signing_secret + "-tampered"
    base = b"v0:" + timestamp.encode("ascii") + b":" + body
    digest = hmac.new(key.encode("utf-8"), base, hashlib.sha256).hexdigest()
    headers = {
        "content-type": content_type,
        "X-Slack-Request-Timestamp": timestamp,
        "X-Slack-Signature": f"v0={digest}",
    }
    return SignedInbound(headers=headers, body=body)


class FakeSlack:
    """A recording stub of the Slack Web + Events API.

    Serves ``chat.postMessage`` (minting a ``ts`` thread anchor), ``chat.postEphemeral``,
    ``views.open`` (minting the view's id), ``views.update``, ``users.info``, ``files.info``,
    ``reactions.add``, ``auth.test`` and ``auth.revoke``. ``calls`` holds each of them under its
    method name and bot token, with the answers a test sets; a message, view or reaction Slack took
    is in its own list too. Any other path answers a loud 500."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host
        self.port = allocate_port()
        self.calls = VendorCalls()
        self.posts: list[dict[str, Any]] = []
        # The ``chat.postEphemeral`` messages: each names the one ``user`` it is shown to.
        self.ephemerals: list[dict[str, Any]] = []
        # The modal views ``views.open`` opened, each with the ``id`` it was opened under.
        self.views: list[dict[str, Any]] = []
        # The ``views.update`` re-renders, in order: each ``{"view_id", "view"}``.
        self.view_updates: list[dict[str, Any]] = []
        # The emoji ``reactions.add`` put, each on the message of ``channel`` named by ``timestamp``.
        self.reactions: list[dict[str, Any]] = []
        # The installation ``auth.test`` answers, by bot token: ``team_id``, ``team`` and ``user_id``.
        self.workspaces: dict[str, dict[str, str]] = {}
        # The file objects ``files.info`` answers, by file id.
        self.files: dict[str, dict[str, Any]] = {}
        # Per-``url_private``-path byte-serving behaviour for the inbound-media ingest suites, keyed
        # by the path a test builds through :meth:`download_url`. ``_media_served`` counts fetches
        # for ``MediaBlob.fail_times``.
        self.media: dict[str, MediaBlob] = {}
        # The workspace that holds a file of ``media``, by the same path; the default one where none is named.
        self.media_teams: dict[str, str] = {}
        self._media_served: dict[str, int] = {}
        # The workspace each message and each modal view was made in, by the ``ts`` or the view's id.
        self._made_in: dict[str, str] = {}
        self._ts = itertools.count(1)
        self._view_ids = itertools.count(1)
        self._server = ThreadedServer(self._build_app(), host, self.port)

    def download_url(self, ref: str) -> str:
        """A ``url_private`` on this stub for media reference ``ref``: it gives the file to a bot token of
        the workspace that holds it, and sends any other request to Slack's sign-in page."""
        return f"http://{self.host}:{self.port}/files/{ref}"

    @property
    def api_base_url(self) -> str:
        """The value ``CHANNEL_SLACK_API_BASE_URL`` points at (the plugin
        addresses ``{api_base_url}/chat.postMessage``)."""
        return f"http://{self.host}:{self.port}/api"

    def start(self) -> None:
        self._server.start()

    def stop(self) -> None:
        self._server.stop()

    def reset(self) -> None:
        self.calls.reset()
        self.posts.clear()
        self.ephemerals.clear()
        self.views.clear()
        self.view_updates.clear()
        self.reactions.clear()
        self.workspaces.clear()
        self.files.clear()
        self.media.clear()
        self.media_teams.clear()
        self._media_served.clear()
        self._made_in.clear()

    def _installation(self, token: str) -> dict[str, str]:
        """The workspace and the bot ``token`` is installed as."""
        return self.workspaces.get(token, _DEFAULT_WORKSPACE)

    def sends_matching(self, text: str) -> list[dict[str, Any]]:
        return [record for record in self.posts if text in record["text"]]

    def build_interactive(
        self, *, signing_secret: str, payload: dict[str, Any], team_id: str | None = None, valid: bool = True
    ) -> SignedInbound:
        """A genuine Block Kit interactivity POST for the interactivity door: the JSON
        ``payload`` rides the single ``payload`` form field (``application/x-www-form-
        urlencoded``), signed by ``_signed``. ``team_id`` is the payload's ``team``: the workspace
        whose bot made the message or the view acted on, where none is given. The caller builds
        the rest of the ``block_actions`` / ``view_submission`` payload shape."""
        acted_on = payload["view"]["id"] if "view" in payload else payload.get("container", {}).get("message_ts")
        team = team_id or self._made_in.get(acted_on, SLACK_TEAM)
        body = urlencode({"payload": json.dumps({"team": {"id": team}, **payload})}).encode()
        return _signed(
            body, content_type="application/x-www-form-urlencoded", signing_secret=signing_secret, valid=valid
        )

    @staticmethod
    def _event_callback(
        event: dict[str, Any], *, signing_secret: str, team_id: str, event_id: str, valid: bool = True, **envelope: Any
    ) -> SignedInbound:
        """The Events API envelope of ``event``, which occurred in the workspace ``team_id``."""
        payload = {"type": "event_callback", "team_id": team_id, "event_id": event_id, "event": event, **envelope}
        return _signed(
            json.dumps(payload).encode(), content_type="application/json", signing_secret=signing_secret, valid=valid
        )

    def build_inbound(
        self,
        *,
        signing_secret: str,
        channel: str,
        thread_ts: str,
        text: str,
        event_id: str,
        team_id: str = SLACK_TEAM,
        occurred_in: str | None = None,
        user: str = SLACK_PARTICIPANT_USER,
        valid: bool = True,
        attachments: list[dict[str, Any]] | None = None,
        blocks: list[dict[str, Any]] | None = None,
    ) -> SignedInbound:
        """A genuine Events API ``event_callback``: a thread reply whose ``thread_ts`` is the
        delivered ``ts``, carrying the sender ``user``, delivered to the installation of the
        workspace ``team_id``. ``occurred_in`` is the workspace of a message written in a shared
        channel, that installation's own where none is given. ``valid=False`` signs under the WRONG
        secret (the fail-closed negative). ``attachments`` rides on the event as a shared
        message's attachments, ``blocks`` as the rich text Slack sends beside ``text``."""
        event: dict[str, Any] = {
            "type": "message",
            "channel": channel,
            "user": user,
            "thread_ts": thread_ts,
            "ts": f"{next(self._ts)}.000100",
            "text": text,
        }
        if attachments is not None:
            event["attachments"] = attachments
        if blocks is not None:
            event["blocks"] = blocks
        return self._event_callback(
            event,
            signing_secret=signing_secret,
            team_id=occurred_in or team_id,
            event_id=event_id,
            valid=valid,
            authorizations=[{"team_id": team_id}],
        )

    def build_inbound_files(
        self,
        *,
        signing_secret: str,
        channel: str,
        files: list[dict[str, Any]],
        event_id: str,
        team_id: str = SLACK_TEAM,
        occurred_in: str | None = None,
        text: str | None = None,
        thread_ts: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        user: str = SLACK_PARTICIPANT_USER,
        valid: bool = True,
    ) -> SignedInbound:
        """A genuine ``file_share`` Events API delivery: a message subtype carrying the sender
        ``user`` and ``files`` (each a Slack file object — ``url_private``/``name``/``mimetype``/
        ``size``), signed and delivered like ``build_inbound``. A file exposing neither
        ``url_private`` nor ``name`` is the channel's unsupported case; every other file bridges
        one turn. ``thread_ts`` makes it a reply in that message's thread; ``attachments`` rides
        on the event as a shared message's attachments."""
        event: dict[str, Any] = {
            "type": "message",
            "subtype": "file_share",
            "channel": channel,
            "user": user,
            "ts": f"{next(self._ts)}.000200",
            "files": files,
        }
        if text is not None:
            event["text"] = text
        if thread_ts is not None:
            event["thread_ts"] = thread_ts
        if attachments is not None:
            event["attachments"] = attachments
        return self._event_callback(
            event,
            signing_secret=signing_secret,
            team_id=occurred_in or team_id,
            event_id=event_id,
            valid=valid,
            authorizations=[{"team_id": team_id}],
        )

    def build_reaction(
        self,
        kind: Literal["reaction_added", "reaction_removed"],
        *,
        signing_secret: str,
        channel: str,
        message_ts: str,
        reaction: str,
        event_id: str,
        team_id: str = SLACK_TEAM,
        user: str = SLACK_PARTICIPANT_USER,
    ) -> SignedInbound:
        """A genuine ``reaction_added`` or ``reaction_removed`` event: ``user`` put the emoji named
        ``reaction`` on the message ``message_ts`` of ``channel``, or took it off, delivered to the
        installation of the workspace ``team_id``."""
        event = {
            "type": kind,
            "user": user,
            "reaction": reaction,
            "item": {"type": "message", "channel": channel, "ts": message_ts},
            "event_ts": f"{next(self._ts)}.000400",
        }
        return self._event_callback(
            event,
            signing_secret=signing_secret,
            team_id=team_id,
            event_id=event_id,
            authorizations=[{"team_id": team_id}],
        )

    def build_tokens_revoked(
        self, *, signing_secret: str, team_id: str = SLACK_TEAM, bot_user_id: str = SLACK_BOT_USER
    ) -> SignedInbound:
        """A genuine ``tokens_revoked`` event: the token of the bot ``bot_user_id`` was revoked in
        the workspace ``team_id``. Slack sends it with no ``authorizations``."""
        event = {"type": "tokens_revoked", "tokens": {"oauth": [], "bot": [bot_user_id]}}
        return self._event_callback(
            event, signing_secret=signing_secret, team_id=team_id, event_id=f"Ev{uuid.uuid4().hex}"
        )

    def _build_app(self) -> FastAPI:
        app = FastAPI()

        @app.post("/api/chat.postMessage")
        async def post_message(request: Request) -> JSONResponse:
            token, payload = bearer_token(request), await request.json()
            if (answer := self.calls.take("chat.postMessage", token, payload)) is not None:
                return answer
            ts = f"{next(self._ts)}.000100"
            self._made_in[ts] = self._installation(token)["team_id"]
            self.posts.append(
                {
                    "token": token,
                    "channel": payload.get("channel"),
                    "text": payload.get("text", ""),
                    "blocks": payload.get("blocks"),
                    "ts": ts,
                }
            )
            # A real ok response names the conversation Slack posted into (``channel``) beside the
            # message ``ts``; the stub posts into the channel it was given.
            return JSONResponse({"ok": True, "channel": payload.get("channel"), "ts": ts})

        @app.post("/api/chat.postEphemeral")
        async def post_ephemeral(request: Request) -> JSONResponse:
            token, payload = bearer_token(request), await request.json()
            if (answer := self.calls.take("chat.postEphemeral", token, payload)) is not None:
                return answer
            self.ephemerals.append(
                {
                    "token": token,
                    "channel": payload.get("channel"),
                    "user": payload.get("user"),
                    "text": payload.get("text", ""),
                    "blocks": payload.get("blocks"),
                }
            )
            return JSONResponse({"ok": True, "message_ts": f"{next(self._ts)}.000300"})

        @app.post("/api/views.open")
        async def views_open(request: Request) -> JSONResponse:
            token, payload = bearer_token(request), await request.json()
            if (answer := self.calls.take("views.open", token, payload)) is not None:
                return answer
            view = {**payload["view"], "id": f"V{next(self._view_ids):08d}"}
            self._made_in[view["id"]] = self._installation(token)["team_id"]
            self.views.append(view)
            return JSONResponse({"ok": True, "view": view})

        @app.post("/api/views.update")
        async def views_update(request: Request) -> JSONResponse:
            payload = await request.json()
            if (answer := self.calls.take("views.update", bearer_token(request), payload)) is not None:
                return answer
            self.view_updates.append({"view_id": payload.get("view_id"), "view": payload.get("view")})
            return JSONResponse({"ok": True})

        @app.post("/api/reactions.add")
        async def reactions_add(request: Request) -> JSONResponse:
            token, payload = bearer_token(request), await request.json()
            if (answer := self.calls.take("reactions.add", token, payload)) is not None:
                return answer
            self.reactions.append(
                {
                    "token": token,
                    "channel": payload.get("channel"),
                    "name": payload.get("name"),
                    "timestamp": payload.get("timestamp"),
                }
            )
            return JSONResponse({"ok": True})

        @app.get("/api/users.info")
        async def users_info(request: Request, user: str) -> JSONResponse:
            answer = self.calls.take("users.info", bearer_token(request), {"user": user})
            # An account that names no time zone.
            return answer or JSONResponse({"ok": True, "user": {"id": user}})

        @app.get("/api/files.info")
        async def files_info(request: Request, file: str) -> JSONResponse:
            answer = self.calls.take("files.info", bearer_token(request), {"file": file})
            if answer is not None:
                return answer
            if file not in self.files:
                return JSONResponse({"ok": False, "error": "file_not_found"})
            return JSONResponse({"ok": True, "file": {"id": file, **self.files[file]}})

        @app.post("/api/auth.test")
        async def auth_test(request: Request) -> JSONResponse:
            token = bearer_token(request)
            answer = self.calls.take("auth.test", token, {})
            return answer or JSONResponse({"ok": True, **self._installation(token)})

        @app.post("/api/auth.revoke")
        async def auth_revoke(request: Request) -> JSONResponse:
            answer = self.calls.take("auth.revoke", bearer_token(request), {})
            return answer or JSONResponse({"ok": True, "revoked": True})

        @app.get("/files/{ref:path}")
        async def download_file(ref: str, request: Request) -> Response:
            token = bearer_token(request)
            holder = self.media_teams.get(ref, SLACK_TEAM)
            if not token or self._installation(token)["team_id"] != holder:
                return Response(status_code=302, headers={"location": "https://slack.com/signin"})
            blob = self.media.get(ref)
            if blob is None:
                return Response(status_code=404)
            return serve_blob(blob, self._media_served, ref)

        _install_catch_all(app, "slack")
        return app
