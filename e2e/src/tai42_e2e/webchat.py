"""Client for the web channel plugin's public chat routes (``/api/channels/web``).

The web channel has no vendor, so there is no recording stub to point it at: its own
public routes ARE the medium. A visitor holds exactly ONE credential — the secret token
the chat page mints into that chat's own cookie (:func:`session_cookie_name`) — and the durable conversation
ADDRESS behind it (the ``visitor_id``) admits nothing: the page registers the pair
server-side, every door resolves the cookie through that registration, and what a visitor
sends is answered with the address it entered.

So a spec that must NAME the address — an ask's ``"<identity>:<visitor id>"`` recipient,
or the transcript key it censuses — reads it out of the registration in the plugin's own
store (:func:`registered_visitor_id`), never off the cookie. Both the channels suite (the
ask/answer half, on the backendless channel stack) and the bridge suite (the full message
round trip) drive the same doors, so the door shapes live here once.

Every method returns the raw ``httpx`` response — a spec asserts the status itself, and
the fail-closed negatives (no cookie, an unregistered token, another visitor's session)
are driven by passing ``cookies``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable
from dataclasses import dataclass, replace
from typing import cast
from urllib.parse import quote

import httpx
import redis as redis_lib

from tai42_e2e.publications import host_header
from tai42_e2e.sse import sse_frames

# The plugin's own key shapes in its store: a session registration holds the visitor id a
# cookie token resolves to, and a transcript stream and a working stream are each keyed by the
# (identity, visitor id) pair. A spec reads them directly when it needs the server-side fact the
# doors withhold.
SESSION_KEY_PREFIX = "channel:web:session:"
TRANSCRIPT_KEY_PREFIX = "channel:web:transcript:"
WORKING_KEY_PREFIX = "channel:web:working:"

_BACKLOG_DONE = "chat.backlog_done"


def session_cookie_name(identity: str) -> str:
    """The cookie a plain-http deployment keeps a visitor's session of the chat ``identity`` under."""
    return f"tai_web_session.{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


def mint_unregistered_token() -> str:
    """A session cookie token in the plugin's minted shape (32 CSPRNG bytes, urlsafe)
    that was never REGISTERED — the negatives' point: it passes the cookie's format
    gate and still resolves to no visitor, so it addresses no conversation and can
    open none."""
    return secrets.token_urlsafe(32)


def _store(store_url: str) -> redis_lib.Redis:
    return redis_lib.Redis.from_url(store_url, decode_responses=True)


def registered_visitor_id(store_url: str, token: str) -> str:
    """The visitor id the server registered ``token`` against — the conversation address
    the cookie stands for, which the doors never disclose. An unregistered token raises:
    a spec that asked for an address must never silently proceed without one."""
    client = _store(store_url)
    try:
        # redis-py types every command as the sync/async union; this client is sync.
        raw = cast(str | None, client.get(f"{SESSION_KEY_PREFIX}{token}"))
    finally:
        client.close()
    if raw is None:
        raise AssertionError(f"no web session registration for the cookie token {token[:8]}...")
    visitor_id = json.loads(raw)["visitor_id"]
    assert isinstance(visitor_id, str), f"malformed web session registration: {raw!r}"
    assert visitor_id, f"web session registration carries a blank visitor_id: {raw!r}"
    return visitor_id


def transcript_keys(store_url: str, identity: str) -> set[str]:
    """Every transcript stream key under ``identity`` right now — the census an
    "opened no conversation" assertion deltas against."""
    client = _store(store_url)
    try:
        return set(cast(Iterable[str], client.scan_iter(match=f"{TRANSCRIPT_KEY_PREFIX}{identity}:*")))
    finally:
        client.close()


async def get_chat_page(
    base_url: str,
    identity: str,
    *,
    query: dict[str, str] | str | None = None,
    cookies: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """GET the chat page and return the RAW response — no cookie is asserted.

    :meth:`WebChatClient.open_page` raises when the door mints no cookie, so it cannot drive
    the refusal legs (a 400 bounds page and a 403 gate page mint none by design): this helper
    is how those legs read the page-door refusal — its status and its ``tai42-refusal-code``
    meta. ``query`` passes through to httpx — a dict for distinct keys, or a raw query string
    for a DUPLICATE key (``"x=1&x=2"``) the door must refuse; ``cookies`` presents an existing
    session (the admitted-reload legs); ``headers`` sets navigation hints (a non-``document``
    ``Sec-Fetch-Dest`` is the non-navigation the door must refuse BEFORE the gate)."""
    # httpx no longer honours per-request cookies (the jar lives on the client), so an
    # existing session is presented by seating it on the client itself.
    async with httpx.AsyncClient(timeout=10.0, cookies=cookies) as client:
        return await client.get(
            f"{base_url.rstrip('/')}/api/channels/web/chat/{identity}",
            params=query,
            headers=headers,
        )


def _host_headers(published_url: str | None) -> dict[str, str]:
    """The headers that name the published address a request is for; none at the platform's own host."""
    return {} if published_url is None else host_header(published_url)


@dataclass
class WebChatClient:
    """One visitor of one web route: a base origin, the route identity, the cookie token
    the visitor holds, and the server-side ``visitor_id`` that token is registered
    against — the conversation's address, known here only because a spec read the
    registration.

    ``published_url`` is the address the chat is published at, where the visitor is there: no
    such name resolves, so each request goes to the base origin with that address's ``Host``."""

    base_url: str
    identity: str
    token: str
    visitor_id: str
    published_url: str | None = None

    @classmethod
    async def open_page(
        cls,
        base_url: str,
        identity: str,
        *,
        store_url: str,
        query: dict[str, str] | None = None,
        published_url: str | None = None,
    ) -> tuple[WebChatClient, httpx.Response]:
        """GET the chat page and adopt the session cookie the server minted, exactly as a
        first-time visitor's browser does, then read the visitor id that token was
        registered against. Raises when the door mints no cookie — without a session
        there is no conversation to open.

        ``query`` appends URL query parameters to the page load. Two are the browser's own
        coordinates the door consumes and never stores: the ``tai_pair`` invite code (the bundle
        submits it once as the visitor's first message) and the ``tai_entry`` gate code. Every
        OTHER name is a link param captured with this session and delivered to the turn's tool
        payload under ``.params`` — the shell HTML is identical either way; the caller stands in
        for the bundle by sending whatever the query implies.

        With ``published_url`` the page is the one at the root of that address."""
        page_path = f"/api/channels/web/chat/{identity}" if published_url is None else "/"
        async with httpx.AsyncClient(timeout=10.0, headers=_host_headers(published_url)) as client:
            response = await client.get(f"{base_url.rstrip('/')}{page_path}", params=query)
        cookie = session_cookie_name(identity)
        token = response.cookies.get(cookie)
        if token is None:
            raise AssertionError(
                f"the chat page for {identity!r} set no {cookie} cookie "
                f"(HTTP {response.status_code}): {response.text[:500]}"
            )
        client_obj = cls(
            base_url=base_url.rstrip("/"),
            identity=identity,
            token=token,
            visitor_id=registered_visitor_id(store_url, token),
            published_url=published_url,
        )
        return client_obj, response

    @property
    def cookies(self) -> dict[str, str]:
        return {session_cookie_name(self.identity): self.token}

    @property
    def recipient(self) -> str:
        """The composite address a web ask or a ``notify_user`` names this visitor by —
        the pair the channel splits back into the transcript key."""
        return f"{self.identity}:{self.visitor_id}"

    @property
    def transcript_key(self) -> str:
        """The plugin's transcript stream key for this visitor's pair — the store a spec
        censuses directly when it needs the write rather than the read."""
        return f"{TRANSCRIPT_KEY_PREFIX}{self.identity}:{self.visitor_id}"

    @property
    def working_key(self) -> str:
        """The plugin's working stream key for this visitor's pair: every ``chat.working`` frame is
        appended there, so its entry ids order the frames."""
        return f"{WORKING_KEY_PREFIX}{self.identity}:{self.visitor_id}"

    def _url(self, path: str) -> str:
        return f"{self.base_url}/api/channels/web{path}"

    def _client(self, timeout: float, cookies: dict[str, str] | None) -> httpx.AsyncClient:
        """A one-shot client carrying the visitor's cookie jar. httpx wants the jar on the
        client, not the request, so every door call gets its own — which also keeps a
        negative's substituted (or absent) cookie from leaking into the next call."""
        return httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            cookies=self.cookies if cookies is None else cookies,
            headers=_host_headers(self.published_url),
        )

    async def asset(self, name: str) -> httpx.Response:
        """GET one built bundle file by the exact name the page's shell links."""
        async with httpx.AsyncClient(timeout=10.0, headers=_host_headers(self.published_url)) as client:
            return await client.get(self._url(f"/assets/{name}"))

    async def send(
        self,
        text: str,
        *,
        identity: str | None = None,
        attachment_ids: list[str] | None = None,
        client_message_id: str | None = None,
        cookies: dict[str, str] | None = None,
    ) -> httpx.Response:
        """POST one visitor message. The address is taken from the cookie's registration
        alone — the body names only the route identity and the text, and ``identity``
        overrides the route name for the refusal legs.

        ``attachment_ids`` are the served-media ids an upload minted (see :meth:`upload`), carried
        in the body only when given so a text-only send stays byte-identical. ``client_message_id``
        is the retry key: two sends carrying the same one resolve to the ONE turn."""
        body: dict[str, object] = {"identity": self.identity if identity is None else identity, "text": text}
        if attachment_ids is not None:
            body["attachment_ids"] = attachment_ids
        if client_message_id is not None:
            body["client_message_id"] = client_message_id
        async with self._client(15.0, cookies) as client:
            return await client.post(self._url("/messages"), json=body)

    async def upload(
        self,
        file_bytes: bytes,
        filename: str,
        content_type: str,
        *,
        identity: str | None = None,
        cookies: dict[str, str] | None = None,
    ) -> httpx.Response:
        """POST one file to the upload door as multipart — the ``file`` part alone, exactly
        as the page's composer does. The address is the cookie's registration; the path's
        identity names the route the session was minted on. Returns the raw response —
        200 carries ``data.{media_id, kind, mime, size, filename, url}``, a rejection its typed
        ``{error, code}``."""
        target = self.identity if identity is None else identity
        files = {"file": (filename, file_bytes, content_type)}
        async with self._client(15.0, cookies) as client:
            return await client.post(self._url(f"/uploads/{quote(target, safe='')}"), files=files)

    async def get_media(self, url: str, *, cookies: dict[str, str] | None = None) -> httpx.Response:
        """GET a served-media reference (``/api/interactions/media/<id>``, an absolute path off the
        page origin — NOT under ``/api/channels/web``). The capability id IS the secret, so no auth
        is needed; the visitor's cookie is carried only to mirror a browser ``<img>`` load."""
        async with self._client(10.0, cookies) as client:
            return await client.get(f"{self.base_url}{url}")

    async def answer(
        self, interaction_id: str, value: object, *, cookies: dict[str, str] | None = None
    ) -> httpx.Response:
        body = {"identity": self.identity, "answer": value}
        async with self._client(15.0, cookies) as client:
            return await client.post(self._url(f"/questions/{interaction_id}/answer"), json=body)

    async def react(self, message_id: str, emoji: str, *, removed: bool = False) -> httpx.Response:
        """POST the visitor's ``emoji`` on the message ``message_id`` names, or its removal. The id is the message's
        id at the medium: an agent's transcript entry is named by it."""
        body = {"identity": self.identity, "emoji": emoji, "removed": removed}
        async with self._client(15.0, None) as client:
            return await client.post(self._url(f"/messages/{quote(message_id, safe='')}/reaction"), json=body)

    async def rotate(
        self,
        *,
        store_url: str,
        identity: str | None = None,
        entry_code: str | None = None,
        cookies: dict[str, str] | None = None,
    ) -> tuple[WebChatClient | None, httpx.Response]:
        """POST the rotate door — the visitor's "new conversation" — and adopt the fresh
        session it mints. Returns ``(client, response)``: the client is a new
        :class:`WebChatClient` bound to the minted token's own ``visitor_id``, or ``None`` when
        the door minted no cookie (a gated route refusing a rotation with no live code). A
        rotation mints a CLEAN registration, so the returned session carries no link params.

        ``entry_code`` carries the URL's ``tai_entry`` value the bundle sends on a gated route;
        it is NEVER logged (a code in CI logs outlives the run)."""
        target = self.identity if identity is None else identity
        body: dict[str, str] = {"identity": target}
        if entry_code is not None:
            body["entry_code"] = entry_code
        async with self._client(15.0, cookies) as client:
            response = await client.post(self._url("/session/rotate"), json=body)
        token = response.cookies.get(session_cookie_name(target))
        if token is None:
            return None, response
        fresh = replace(self, identity=target, token=token, visitor_id=registered_visitor_id(store_url, token))
        return fresh, response

    @contextlib.asynccontextmanager
    async def hold_stream(self, *, deadline: float = 20.0) -> AsyncIterator[httpx.Response]:
        """Open the SSE door and HOLD it open for the block's duration, yielding the
        response with its status already known.

        The stream-slot cap is counted per open stream, so proving it needs streams that
        stay open; a refused open is a plain JSON body, read here so the caller can assert
        on it without touching the stream again.

        An admitted stream is held only once its FIRST FRAME has arrived: the server takes
        the slot inside the SSE generator's body, which runs after the response start the
        status here comes from, so a caller that opened on the status alone could open the
        next stream against a slot not yet counted. Reading one frame is the arrival the
        slot is guaranteed by.

        That read's chunk iterator is then held for the whole block: an ABANDONED httpx
        chunk iterator is closed when it is collected, and closing it tears down the
        connection under this response — the held stream would end and hand its slot
        straight back."""
        async with (
            self._client(deadline, None) as client,
            client.stream("GET", self._url(f"/stream?identity={self.identity}")) as response,
        ):
            if response.status_code != 200:
                await response.aread()
                yield response
                return
            # httpx types the chunk iterator as a plain iterator; it is an async generator,
            # and closing it explicitly at the end of the block is what keeps its teardown
            # inside the hold rather than at some later collection.
            chunks = cast("AsyncGenerator[str]", response.aiter_text())
            async with contextlib.aclosing(chunks):
                await _await_first_frame(chunks)
                yield response

    async def frames(
        self,
        *,
        until: Callable[[str, dict], bool] | None = None,
        deadline: float = 12.0,
    ) -> list[tuple[str, dict]]:
        """Open the SSE door and collect its frames as ``(event, data)`` pairs.

        With no ``until`` this is a REPLAY read: it returns the backlog at the
        ``chat.backlog_done`` marker. With ``until`` it is an AWAIT read: the predicate is
        applied to EVERY frame, backlog and live tail alike, and the collected frames are
        returned at the first one it accepts. Judging the backlog too is what lets a spec
        start the awaited write concurrently with the open: a frame written before the
        stream opened arrives in the backlog and still satisfies the wait, where a
        live-only predicate would wait out the deadline for a frame already delivered.
        (The plugin's own cursor capture guarantees something narrower: the tail cursor is
        taken before the backlog read, so no frame falls BETWEEN the two.)

        The stream is the page's only read path, so a spec proving replay or delivery comes
        through here and not the store behind it. A deadline reached without the awaited
        frame raises — a short read is never returned as an absence."""
        collected: list[tuple[str, dict]] = []
        url = self._url(f"/stream?identity={self.identity}")
        async with (
            self._client(deadline, None) as client,
            client.stream("GET", url) as response,
        ):
            if response.status_code != 200:
                await response.aread()
                raise AssertionError(f"web stream door refused: HTTP {response.status_code}: {response.text[:500]}")
            async for raw in sse_frames(response):
                event, data = _parse_frame(raw)
                if event is None:
                    continue  # a keepalive comment carries no event line
                if event == _BACKLOG_DONE:
                    if until is None:
                        return collected
                    continue
                collected.append((event, data))
                if until is not None and until(event, data):
                    return collected
        raise AssertionError(f"web stream closed before {_BACKLOG_DONE if until is None else 'the awaited frame'}")


async def _await_first_frame(chunks: AsyncIterator[str]) -> None:
    """Read an open stream's chunks up to its first complete frame and stop there, leaving
    the iterator suspended for its holder to close.

    Always terminates on a live door: the backlog is followed by the
    ``chat.backlog_done`` marker, so a frame is due whether or not the transcript has
    entries. A stream that closes without one raises — an empty read is never taken for a
    held stream."""
    buffer = ""
    async for chunk in chunks:
        buffer += chunk
        if "\n\n" in buffer:
            return
    raise AssertionError("web stream closed before its first frame")


def _parse_frame(raw: str) -> tuple[str | None, dict]:
    """One SSE frame's event name and decoded payload; ``(None, {})`` for a comment frame."""
    event: str | None = None
    data: dict = {}
    for line in raw.splitlines():
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data = json.loads(line[len("data:") :].strip())
    return event, data
