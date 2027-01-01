"""The chat at an address of its own: its page and its doors through the platform's published surface."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp
from tai42_contract.interactions import IngestedMedia, MediaOrigin
from tai42_contract.interactions.models.media import MEDIA_ROUTE_PREFIX
from tai42_contract.publications import PublicationOwnership, PublicationSettings
from tai42_contract.versioning.models import ActiveVersion
from tai42_kit.doors import registrations_fresh
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.settings import reset_all_settings
from tai42_skeleton.app.channels_facet import ChannelsFacet
from tai42_skeleton.app.raw_path_route import RawPathRoute
from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcherTable
from tai42_skeleton.middleware import body_limit
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.publications import kinds, surface
from tai42_skeleton.publications.bodies import empty_body
from tai42_skeleton.publications.host_match import PublishedVersion
from tai42_skeleton.publications.settings_store import PublicationSettingsRow
from tai42_skeleton.publications.store import PublicationRecord
from tai42_skeleton.publications.surface import PublishedSurface

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web.channel_door import CHANNEL_NAME
from tai42_channel_web.page import REFUSAL_CODE_META
from tai42_channel_web.published_chat import PublishedChat

from .conftest import (
    ENTRY_ASSET,
    IDENTITY,
    MOUNT_BASE,
    _set_own,
    make_ingested_media,
)

pytestmark = pytest.mark.usefixtures("web_env", "fake_redis", "public_build")

_HOST = "my-chat.pages.example.net"
_ORIGIN = f"https://{_HOST}"
_PICTURE_ID = "p" * 43
_PICTURE = b"\x89PNG-picture"
_PLATFORM_BODY_BYTES = 1000
_CHAT_FILE_BYTES = 2000


class _HeldMedia:
    """The platform's stored media in memory: what an upload ingests, served by its id."""

    def __init__(self) -> None:
        self.files = {_PICTURE_ID: _PICTURE}

    async def ingest_media(
        self, *, source: AsyncIterator[bytes], origin: MediaOrigin, own: MediaIngestOwn | None, **_described: Any
    ) -> IngestedMedia:
        data = b"".join([chunk async for chunk in source])
        ingested = make_ingested_media(size=len(data))
        self.files[ingested.media_id] = data
        return ingested

    async def serve(self, request: Request) -> Response:
        return Response(self.files[request.path_params["media_id"]], media_type="image/png")


def _registry_of(rows: list[Any]) -> RouteRegistry:
    """The platform's record of the plugin's routes ``rows``, under the channel's mount."""
    registry = RouteRegistry()
    for row in rows:
        path = f"{MOUNT_BASE}{row.path}"
        registry.record(
            path=path,
            methods=row.methods,
            name=None,
            door=row.door,
            handler=row.handler,
            summary=row.summary,
            tags=row.tags,
            authed=False,
            public=True,
            request_model=None,
            response_model=None,
            no_body_reason="the body is the route's own",
            declared=row.declared,
        )
        if row.raw_path_matched:
            registry.mark_raw_path_matched(path)
    return registry


def _served(row: Any) -> Route:
    route = RawPathRoute if row.raw_path_matched else Route
    return route(f"{MOUNT_BASE}{row.path}", row.handler, methods=row.methods)


@pytest.fixture
def platform(stub_app: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[ASGIApp]:
    """The chat's own routes and the stored media, behind the platform's body bound."""
    stub_app.media = _HeldMedia()
    rows = [route for route in stub_app.http.routes if route.action is None]
    with registrations_fresh():
        ChannelsFacet(SimpleNamespace()).declare_door(CHANNEL_NAME, "tai42_channel_web.routes")  # type: ignore[arg-type]
        bounds = RouteMatcherTable(body_limit._project_body_cap, _registry_of(rows))
        monkeypatch.setattr(body_limit, "_body_limit_route_matchers_obj", bounds)
        media = Route(f"{MEDIA_ROUTE_PREFIX}{{media_id}}", stub_app.media.serve)
        yield BodyLimitMiddleware(Starlette(routes=[*map(_served, rows), media]))


@pytest.fixture
def _chat_kind() -> Iterator[None]:
    """The page kind ``chat`` is registered."""
    kinds.reset_page_kind_registry()
    kinds.register_page_kind(PublishedChat(MOUNT_BASE))
    yield
    kinds.reset_page_kind_registry()


@pytest.fixture
def visitor(platform: ASGIApp, _chat_kind: None, monkeypatch: pytest.MonkeyPatch) -> httpx.AsyncClient:
    """A visitor's browser at the published address of the chat :data:`IDENTITY`."""
    _publish(monkeypatch, IDENTITY)
    return httpx.AsyncClient(transport=httpx.ASGITransport(PublishedSurface(platform)), base_url=_ORIGIN)


def _publish(monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    """Publish the chat ``target`` at :data:`_HOST`."""
    body = empty_body("chat")
    record = PublicationRecord(1, "my-chat", PublicationOwnership(owner="alice"), ActiveVersion(1, 1, body))

    async def published_at(host: str) -> PublishedVersion | None:
        return PublishedVersion(record, 1, body) if host == _HOST else None

    async def settings_of(_document_id: int) -> PublicationSettingsRow:
        return PublicationSettingsRow(PublicationSettings(target=target))

    monkeypatch.setattr(surface, "published_at", published_at)
    monkeypatch.setattr(surface, "publication_settings_store", lambda: SimpleNamespace(get=settings_of))


async def _send(visitor: httpx.AsyncClient, text: str = "hello", **headers: str) -> httpx.Response:
    """The answer to the message ``text``, posted as the page posts it."""
    body = {"identity": IDENTITY, "text": text}
    return await visitor.post(f"{MOUNT_BASE}/messages", json=body, headers={"Origin": _ORIGIN, **headers})


async def _upload(visitor: httpx.AsyncClient, data: bytes) -> httpx.Response:
    return await visitor.post(f"{MOUNT_BASE}/uploads/{IDENTITY}", files={"file": ("a.png", data, "image/png")})


@pytest.mark.parametrize("identity", [IDENTITY, "site/alpha"])
async def test_the_root_is_the_chat_page_of_the_target(
    visitor: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    _publish(monkeypatch, identity)
    page = await visitor.get("/")
    assert page.status_code == 200
    assert f'data-identity="{identity}" data-api-base="{MOUNT_BASE}" data-deployment-root=""' in page.text
    assert (await visitor.get(f"{MOUNT_BASE}/assets/{ENTRY_ASSET}")).status_code == 200


async def test_the_page_s_cookie_is_the_published_host_s_own(visitor: httpx.AsyncClient) -> None:
    cookie = (await visitor.get("/")).headers["Set-Cookie"]
    name, *attributes = cookie.split("; ")
    assert name.startswith("__Host-")
    assert {"Path=/", "Secure"} <= set(attributes)
    assert "domain" not in cookie.lower()


async def test_a_second_visit_keeps_the_session(visitor: httpx.AsyncClient) -> None:
    first, second = [(await visitor.get("/")).headers["Set-Cookie"] for _ in range(2)]
    assert first == second


async def test_a_message_goes_into_the_visitor_s_conversation(visitor: httpx.AsyncClient, stub_app: Any) -> None:
    await visitor.get("/")
    assert (await _send(visitor)).status_code == 200
    (accepted,) = stub_app.conversations.accept_calls
    assert (accepted["our_identity"], accepted["text"]) == (IDENTITY, "hello")


async def test_a_stored_picture_is_served_at_the_published_host(visitor: httpx.AsyncClient) -> None:
    picture = await visitor.get(f"{MEDIA_ROUTE_PREFIX}{_PICTURE_ID}")
    assert (picture.status_code, picture.content) == (200, _PICTURE)


async def test_an_upload_is_bound_by_the_chat_s_own_cap_and_not_the_platform_s(
    visitor: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_BODY_LIMIT_MAX_BODY_BYTES", str(_PLATFORM_BODY_BYTES))
    reset_all_settings()
    await _set_own(media={f"max_{kind}_bytes": _CHAT_FILE_BYTES for kind in ("image", "audio", "video", "document")})
    await visitor.get("/")

    uploaded = await _upload(visitor, b"x" * _CHAT_FILE_BYTES)
    assert uploaded.status_code == 200
    assert (await visitor.get(uploaded.json()["data"]["url"])).content == b"x" * _CHAT_FILE_BYTES

    over = await _upload(visitor, b"x" * (_CHAT_FILE_BYTES + 16 * 1024))
    assert (over.status_code, "this route's declared limit" in over.json()["error"]) == (413, True)
    message = await _send(visitor, "x" * _PLATFORM_BODY_BYTES)
    assert (message.status_code, "TAI_BODY_LIMIT_MAX_BODY_BYTES" in message.json()["error"]) == (413, True)


async def test_the_page_s_own_refusal_reaches_the_visitor(visitor: httpx.AsyncClient) -> None:
    refused = await visitor.get("/", headers={"Sec-Fetch-Dest": "image"})
    assert refused.status_code == 403
    assert f'<meta name="{REFUSAL_CODE_META}" content="not_a_navigation">' in refused.text
    assert "Set-Cookie" not in refused.headers


async def test_a_door_s_own_refusals_reach_the_visitor(visitor: httpx.AsyncClient) -> None:
    no_session = await _send(visitor)
    assert (no_session.status_code, no_session.json()["code"]) == (401, "session_missing")
    foreign = await _send(visitor, Origin="https://www.example.org")
    assert (foreign.status_code, foreign.json()["code"]) == (403, "origin_mismatch")
