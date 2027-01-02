"""The published surface before the platform's app: what each host reaches, and what binds a request answered there."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from tai42_contract.app import DeclaredRouteMetadata
from tai42_contract.publications import PublicationSettings, PublicationVersionBody
from tai42_kit.clients.testing import client_ctx_yielding
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton import asgi
from tai42_skeleton.app.instance import app
from tai42_skeleton.app.route_registry.generation_view import GenerationView
from tai42_skeleton.app.route_registry.registry import RouteRegistry
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcherTable
from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.middleware import body_limit, rate_limit
from tai42_skeleton.middleware.body_limit import BodyLimitMiddleware
from tai42_skeleton.middleware.rate_limit import RateLimitMiddleware
from tai42_skeleton.publications import kinds, surface
from tai42_skeleton.publications.places import version_file_key
from tai42_skeleton.publications.surface import PublishedSurface
from tai42_skeleton.settings.body_limit import BodyLimitSettings
from tai42_skeleton.settings.rate_limit import RateLimitSettings

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.app_storage import install_app_storage
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.publications_pg import FakePublicationsPg, serve_fake_publications_pg
from ..publications._pages import PagesKind
from ..publications._published_world import (
    PLATFORM_ANSWER,
    PLATFORM_HOST,
    PUBLISH_DOMAIN,
    made,
    publish,
    publish_under,
    settings_reads,
    visitor,
)

_NOTES = f"notes.{PUBLISH_DOMAIN}"
_NEWS = f"news.{PUBLISH_DOMAIN}"
_NOTHING_HERE = "There is nothing at this address."
_NOT_SERVED = "This address does not serve that request."
_TOOL = "/_tai42/tools/page_double"
_LISTS_THE_TOOL = PublicationSettings(tools=["page_double"], domain="www.example.org")


@pytest.fixture(autouse=True)
def publications_pg(monkeypatch: pytest.MonkeyPatch) -> FakePublicationsPg:
    """Publications stand under ``pages.example.net`` over an in-memory Postgres."""
    publish_under(monkeypatch)
    return serve_fake_publications_pg(monkeypatch)


@pytest.fixture(autouse=True)
def storage(monkeypatch: pytest.MonkeyPatch) -> InMemoryBytesStorage:
    provider = InMemoryBytesStorage()
    install_app_storage(monkeypatch, provider)
    return provider


@pytest.fixture
def pages_kind() -> Iterator[None]:
    """The page kind ``pages`` is registered."""
    kinds.reset_page_kind_registry()
    kinds.register_page_kind(PagesKind())
    yield
    kinds.reset_page_kind_registry()


def _stored(storage: InMemoryBytesStorage, body: PublicationVersionBody, path: str, data: bytes) -> None:
    assert body.preview is not None
    storage.put(version_file_key(body.store, body.preview, path), data, "text/plain")


async def _news() -> None:
    await made("news", "pages", content=False, settings=PublicationSettings(target="one", tools=["page_double"]))


# -- what each host reaches -----------------------------------------------------


async def test_a_published_host_serves_its_files_and_no_path_of_the_platform(storage: InMemoryBytesStorage) -> None:
    _stored(storage, (await made("notes")).live.body, "a.txt", b"hello")
    client = visitor(_NOTES)
    assert (await client.get("/a.txt")).text == "hello"
    for path in ("/api/publications", "/pages/one", "/mcp"):
        answer = await client.get(path)
        assert (answer.status_code, _NOTHING_HERE in answer.text) == (404, True)


async def test_a_published_host_serves_every_path_of_its_own_the_probes_among_them(
    storage: InMemoryBytesStorage,
) -> None:
    body = (await made("notes")).live.body
    _stored(storage, body, "health", b"mine")
    _stored(storage, body, "ready", b"mine too")
    client = visitor(_NOTES)
    assert [(await client.get(path)).text for path in ("/health", "/ready")] == ["mine", "mine too"]


async def test_a_publication_s_file_is_not_at_the_platform_s_host(storage: InMemoryBytesStorage) -> None:
    _stored(storage, (await made("notes")).live.body, "a.txt", b"hello")
    assert (await visitor(PLATFORM_HOST).get("/a.txt")).text == PLATFORM_ANSWER


async def test_a_preview_address_and_a_custom_domain_serve_their_version_s_files(
    storage: InMemoryBytesStorage,
) -> None:
    first = (await made("notes", settings=_LISTS_THE_TOOL)).live.body
    live = await publish("notes")
    _stored(storage, first, "a.txt", b"first")
    _stored(storage, live, "a.txt", b"live")
    preview = await visitor(f"notes--{first.preview}.{PUBLISH_DOMAIN}").get("/a.txt")
    domain = await visitor("www.example.org").get("/a.txt")
    assert (preview.text, preview.headers["ETag"]) == ("first", f'"{first.store}.{first.preview}"')
    assert (domain.text, domain.headers["ETag"]) == ("live", f'"{live.store}.{live.preview}"')


async def test_a_label_that_names_nothing_meets_the_page() -> None:
    answer = await visitor(_NOTES).get("/")
    assert (answer.status_code, _NOTHING_HERE in answer.text) == (404, True)


@pytest.mark.usefixtures("pages_kind")
async def test_a_page_kind_s_host_reaches_its_page_and_its_prefixes_alone() -> None:
    await _news()
    client = visitor(_NEWS)
    assert [(await client.get(path)).text for path in ("/", "/pages/one/a")] == [PLATFORM_ANSWER] * 2
    answer = await client.get("/api/publications")
    assert (answer.status_code, _NOTHING_HERE in answer.text) == (404, True)


async def test_a_platform_mounted_under_a_path_serves_below_it(storage: InMemoryBytesStorage) -> None:
    _stored(storage, (await made("notes")).live.body, "a.txt", b"hello")
    host = Starlette(routes=[Mount("/tai", app=PublishedSurface(_refusing))])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(host), base_url=f"http://{_NOTES}") as client:
        assert (await client.get("/tai/a.txt")).text == "hello"
        assert (await client.get("/tai/_tai42/x")).status_code == 404


async def test_a_failing_store_reaches_the_caller_of_the_surface(publications_pg: FakePublicationsPg) -> None:
    publications_pg.fault = ("SELECT d.id, d.name, d.ownership", ConnectionError("the database is down"))
    with pytest.raises(ConnectionError, match="the database is down"):
        await visitor(_NOTES).get("/")


async def _refusing(_scope: Scope, _receive: Receive, _send: Send, **_given: object) -> None:
    raise AssertionError("the request reached what is not to be asked")


# -- a WebSocket ------------------------------------------------------------------


@pytest.fixture
def no_app_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request to an app fails the test."""
    monkeypatch.setattr(surface, "serve_app", _refusing)


def _opened(host: str, platform: ASGIApp) -> WebSocketDenialResponse:
    """The answer to the opening request of a WebSocket to ``host``, which nothing accepts."""
    client = TestClient(PublishedSurface(platform), headers={"Host": host})
    with pytest.raises(WebSocketDenialResponse) as refused, client.websocket_connect("/live"):
        raise AssertionError("the WebSocket was accepted")
    return refused.value


@pytest.mark.usefixtures("no_app_is_asked")
async def test_a_websocket_to_an_app_is_not_served_and_is_charged(charges: _Charges) -> None:
    await made("board", "app", settings=PublicationSettings(domain="www.example.org"))
    for host in (f"board.{PUBLISH_DOMAIN}", "www.example.org"):
        answer = await asyncio.to_thread(_opened, host, _refusing)
        assert (answer.status_code, _NOT_SERVED in answer.text) == (501, True)
    assert charges.families == ["published"] * 2


@pytest.mark.usefixtures("no_app_is_asked")
async def test_a_websocket_to_an_app_over_the_budget_gets_the_limiter_s_own_answer(charges: _Charges) -> None:
    await made("board", "app")
    charges.over = True
    answer = await asyncio.to_thread(_opened, f"board.{PUBLISH_DOMAIN}", _refusing)
    assert (answer.status_code, answer.headers["Retry-After"]) == (429, "7")


# -- the paths that are the platform's on every published host ------------------


@pytest.mark.parametrize("path", ["/_tai42/", "/_tai42/a.txt", "/_tai42/tools/", "/_tai42/tools/a/b"])
async def test_a_reserved_path_serves_no_file(storage: InMemoryBytesStorage, path: str) -> None:
    body = (await made("notes")).live.body
    _stored(storage, body, path.removeprefix("/"), b"mine")
    answer = await visitor(_NOTES).get(path)
    assert (answer.status_code, _NOTHING_HERE in answer.text) == (404, True)


@pytest.mark.usefixtures("pages_kind")
async def test_a_reserved_path_of_a_page_kind_s_host_reaches_no_page() -> None:
    await _news()
    answer = await visitor(_NEWS, platform=_refusing).get("/_tai42/a")
    assert (answer.status_code, _NOTHING_HERE in answer.text) == (404, True)


async def test_a_tool_is_called_by_post_alone() -> None:
    await made("notes", settings=_LISTS_THE_TOOL)
    answer = await visitor(_NOTES).get(_TOOL)
    assert (answer.status_code, answer.headers["Allow"], _NOT_SERVED in answer.text) == (405, "POST", True)


@asynccontextmanager
async def _serving_page_tools(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    set_execution_gate(monkeypatch, enable=False)
    manifest = {
        "tools": [{"title": "page", "module": "tests.publications._page_tools"}],
        "default_routers": "none",
    }
    async with app.app_context(Manifest.model_validate(manifest)):
        yield


@pytest.mark.usefixtures("unbound_with_registries_restored", "pages_kind")
async def test_every_address_of_an_enabled_publication_runs_the_tools_it_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    first = (await made("notes", settings=_LISTS_THE_TOOL)).live.body
    await publish("notes")
    await _news()
    hosts = [_NOTES, f"notes--{first.preview}.{PUBLISH_DOMAIN}", "www.example.org", _NEWS]
    async with _serving_page_tools(monkeypatch):
        answers = [await visitor(host).post(_TOOL, json={"number": 4}) for host in hosts]
        unlisted = await visitor(_NOTES).post("/_tai42/tools/page_whoami", json={})
    assert [(answer.status_code, answer.json()) for answer in answers] == [(200, {"data": 8})] * 4
    assert (unlisted.status_code, unlisted.json()) == (404, {"error": "no such tool"})


async def test_a_tool_s_call_reads_the_settings_once_at_every_address(publications_pg: FakePublicationsPg) -> None:
    body = (await made("notes", settings=_LISTS_THE_TOOL)).live.body
    for host in (_NOTES, f"notes--{body.preview}.{PUBLISH_DOMAIN}"):
        publications_pg.executed.clear()
        assert (await visitor(host).post("/_tai42/tools/unlisted", json={})).json() == {"error": "no such tool"}
        assert settings_reads(publications_pg) == 1


async def test_a_disabled_publication_s_tools_meet_the_page() -> None:
    record = await made("notes", settings=_LISTS_THE_TOOL, enabled=False)
    for host in (_NOTES, f"notes--{record.live.body.preview}.{PUBLISH_DOMAIN}", "www.example.org"):
        answer = await visitor(host).post(_TOOL, json={"number": 4})
        assert (answer.status_code, _NOTHING_HERE in answer.text) == (404, True)


# -- the budget and the body bound ------------------------------------------------


class _Charges:
    """The families charged, in order; each is over its budget while ``over``."""

    def __init__(self) -> None:
        self.families: list[str] = []
        self.over = False

    async def count(self, _redis: object, _prefix: str, family: str, *_budget: object) -> int | None:
        self.families.append(family)
        return 7 if self.over else None


@pytest.fixture
def charges(monkeypatch: pytest.MonkeyPatch) -> _Charges:
    """The limiter is on, and counts in memory."""
    monkeypatch.setenv("TAI_RATE_LIMIT_REDIS_URL", "redis://localhost:6379/0")
    settings = RateLimitSettings()
    charges = _Charges()
    monkeypatch.setattr(rate_limit, "rate_limit_settings", lambda: settings)
    monkeypatch.setattr(rate_limit, "client_ctx", client_ctx_yielding(SimpleNamespace()))
    monkeypatch.setattr(rate_limit, "_retry_after", charges.count)
    return charges


@pytest.fixture
def ten_byte_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``TAI_BODY_LIMIT_MAX_BODY_BYTES`` is 10."""
    for module in (body_limit, surface):
        monkeypatch.setattr(module, "body_limit_settings", lambda: BodyLimitSettings(max_body_bytes=10))


@pytest.mark.usefixtures("pages_kind")
async def test_everything_the_surface_answers_is_charged_to_one_family(
    storage: InMemoryBytesStorage, charges: _Charges
) -> None:
    _stored(storage, (await made("notes", settings=_LISTS_THE_TOOL)).live.body, "a.txt", b"hello")
    await _news()
    asked = [(_NOTES, "/a.txt"), (_NOTES, "/none"), (_NOTES, _TOOL), (f"none.{PUBLISH_DOMAIN}", "/"), (_NEWS, "/none")]
    for host, path in asked:
        await visitor(host).get(path)
    assert charges.families == ["published"] * len(asked)


@pytest.mark.parametrize("path", ["/a.txt", "/none", _TOOL])
async def test_over_the_budget_the_answer_is_the_limiter_s_own(charges: _Charges, path: str) -> None:
    await made("notes", settings=_LISTS_THE_TOOL)
    charges.over = True
    answer = await visitor(_NOTES).post(path)
    assert (answer.status_code, answer.headers["Retry-After"]) == (429, "7")
    assert answer.json() == {"error": "rate limit exceeded"}


async def test_a_request_to_the_platform_is_charged_nothing_by_the_surface(charges: _Charges) -> None:
    await visitor(PLATFORM_HOST).get("/")
    await visitor("www.example.org").get("/")
    assert charges.families == []


async def _in_chunks() -> AsyncIterator[bytes]:
    yield b'{"number'
    yield b'": 4}   '


@pytest.mark.usefixtures("ten_byte_bodies")
async def test_a_body_over_the_bound_meets_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    await made("notes", settings=_LISTS_THE_TOOL)

    async def reads(request: Request, *_args: object, **_kwargs: object) -> Response:
        await request.body()
        raise AssertionError("the body was read whole")

    monkeypatch.setattr(surface, "run_published_tool", reads)
    client = visitor(_NOTES)
    declared = [await client.post(path, content=b"x" * 11) for path in ("/a.txt", _TOOL)]
    counted = await client.post(_TOOL, content=_in_chunks())
    for answer in (*declared, counted):
        assert (answer.status_code, _NOT_SERVED in answer.text) == (413, True)


async def _takes_an_upload(request: Request) -> Response:
    return PlainTextResponse(str(len(await request.body())))


@pytest.fixture
def platform_with_an_upload(monkeypatch: pytest.MonkeyPatch) -> ASGIApp:
    """A platform behind its own limiter and body bound, whose page takes an upload of 40 bytes."""
    registry = RouteRegistry()
    registry.record(
        path="/pages/one/upload",
        methods=["POST"],
        name=None,
        handler=_takes_an_upload,
        summary="an upload of the page",
        tags=["synthetic"],
        authed=False,
        request_model=None,
        response_model=None,
        no_body_reason="synthetic door: plain text",
        public=True,
        action=None,
        declared=DeclaredRouteMetadata(
            reload_gated=False,
            reads_body=True,
            error_statuses=(),
            success_status=200,
            rate_limit_family="page_uploads",
            max_body_bytes=40,
        ),
        door=TEST_ROUTES_DOOR.name,
    )
    monkeypatch.setattr(rate_limit, "_route_matchers_obj", RouteMatcherTable(rate_limit._project_family, registry))
    monkeypatch.setattr(rate_limit, "_family_budgets_view", GenerationView(registry, rate_limit.family_budgets))
    monkeypatch.setattr(
        body_limit, "_body_limit_route_matchers_obj", RouteMatcherTable(body_limit._project_body_cap, registry)
    )
    routes = [Route("/pages/one/upload", _takes_an_upload, methods=["POST"])]
    return RateLimitMiddleware(BodyLimitMiddleware(Starlette(routes=routes)))


@pytest.mark.usefixtures("ten_byte_bodies", "pages_kind")
async def test_a_dispatched_request_is_bound_by_the_platform_alone(
    platform_with_an_upload: ASGIApp, charges: _Charges
) -> None:
    await _news()
    client = visitor(_NEWS, platform=platform_with_an_upload)
    within = await client.post("/pages/one/upload", content=b"x" * 40)
    over = await client.post("/pages/one/upload", content=b"x" * 41)
    assert (within.status_code, within.text) == (200, "40")
    assert (over.status_code, "this route's declared limit" in over.json()["error"]) == (413, True)
    assert charges.families == ["page_uploads"] * 2


# -- its place in the serving app -------------------------------------------------


class _Platform:
    """A platform app that keeps the scopes it is handed."""

    def __init__(self) -> None:
        self.scopes: list[Scope] = []

    async def __call__(self, scope: Scope, _receive: Receive, _send: Send) -> None:
        self.scopes.append(scope)


class _WrappedPlatform(_Platform):
    """A platform app wrapped around the one whose lifespan runs it."""

    def __init__(self, inner: object) -> None:
        super().__init__()
        self.mcp_lifespan_app = inner


async def _never(*_message: Message) -> Any:
    raise AssertionError("the surface used the channel")


@pytest.mark.parametrize("scope_type", ["websocket", "lifespan"])
async def test_a_scope_that_is_no_http_request_reaches_the_platform_as_it_came(scope_type: str) -> None:
    await made("notes")
    platform = _Platform()
    scope: Scope = {"type": scope_type, "path": "/", "headers": [(b"host", _NOTES.encode())]}
    await PublishedSurface(platform)(scope, _never, _never)
    assert platform.scopes == [scope]


def test_the_surface_names_the_app_whose_lifespan_runs_the_platform() -> None:
    bare = _Platform()
    assert PublishedSurface(bare).mcp_lifespan_app is bare
    inner = SimpleNamespace()
    assert PublishedSurface(_WrappedPlatform(inner)).mcp_lifespan_app is inner


@pytest.mark.parametrize(("transport", "stateless"), [("http", False), ("http", True), ("sse", False)])
async def test_the_surface_stands_before_the_platform_s_app_on_every_transport(
    transport: asgi.Transport, stateless: bool
) -> None:
    platform = _Platform()
    built = SimpleNamespace(http_app=lambda **_options: platform, sse_app=lambda: platform)
    serving = asgi._build_inner_app(built, transport, stateless)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(serving), base_url=f"http://{_NOTES}") as client:
        assert _NOTHING_HERE in (await client.get("/")).text
    assert platform.scopes == []


@pytest.mark.usefixtures("unbound_with_registries_restored")
def test_the_publications_routes_hold_the_operation_the_surface_asks_for() -> None:
    assert "get_publishing" in {route.name for route in load_all_routes()}
