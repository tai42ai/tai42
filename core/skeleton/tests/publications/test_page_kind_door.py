"""A page kind's door: the root and the kind's prefixes are the platform's app's, anything else a visitor page's."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send

from tai42_skeleton.publications import kinds
from tai42_skeleton.publications.page_kind_door import page_kind_request
from tai42_skeleton.publications.visitor_pages import NOTHING_HERE, NOTHING_PUBLISHED, VisitorCase, not_served

from ._pages import PagesKind

_HOST = "news.example.net"


@pytest.fixture(autouse=True)
def _pages_kind() -> Iterator[None]:
    kinds.reset_page_kind_registry()
    kinds.register_page_kind(PagesKind())
    yield
    kinds.reset_page_kind_registry()


async def _echo(request: Request) -> Response:
    """What the page's own door was asked, with a cookie and a header of its own."""
    asked = {
        "method": request.method,
        "id": request.path_params["id"],
        "query": request.url.query,
        "host": request.headers["host"],
        "cookies": request.cookies,
        "body": (await request.body()).decode(),
    }
    response = JSONResponse(asked, status_code=202, headers={"X-Page": "own"})
    response.set_cookie("__Host-visit", "two", secure=True)
    return response


async def _private(_request: Request) -> Response:
    return PlainTextResponse("the platform's own")


_PLATFORM = Starlette(
    routes=[
        Route("/", _private),
        Route("/private", _private),
        Route("/pages/{id:path}", _echo, methods=["GET", "POST"]),
    ]
)


def _visitor(target: str = "one") -> TestClient:
    """A visitor of a publication of the page ``target``, its dispatched requests answered by the platform."""

    async def published(scope: Scope, receive: Receive, send: Send) -> None:
        await _PLATFORM(_dispatched(scope, target=target), receive, send)

    return TestClient(published, base_url=f"https://{_HOST}")


def _scope(path: str, *, root_path: str = "") -> Scope:
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "root_path": root_path,
        "query_string": b"topic=news",
        "headers": [(b"host", _HOST.encode()), (b"cookie", b"visit=one")],
        "state": {},
    }


def _dispatched(scope: Scope, *, target: str = "one") -> Scope:
    """The scope the platform's app gets for ``scope``."""
    given = page_kind_request(scope, kind="pages", target=target)
    assert not isinstance(given, VisitorCase)
    return given


def test_the_root_is_answered_by_the_target_s_page() -> None:
    answer = _visitor().get("/?topic=news", headers={"Cookie": "visit=one"})
    assert answer.json() == {
        "method": "GET",
        "id": "one",
        "query": "topic=news",
        "host": _HOST,
        "cookies": {"visit": "one"},
        "body": "",
    }


def test_a_prefixed_path_is_answered_by_the_page_s_own_door() -> None:
    answer = _visitor().post("/pages/one/notes?x=1", content="hello", headers={"Cookie": "visit=one"})
    assert answer.json() == {
        "method": "POST",
        "id": "one/notes",
        "query": "x=1",
        "host": _HOST,
        "cookies": {"visit": "one"},
        "body": "hello",
    }


def test_the_page_s_answer_reaches_the_visitor_as_it_is() -> None:
    answer = _visitor().get("/")
    assert answer.status_code == 202
    assert answer.headers["X-Page"] == "own"
    assert answer.headers["Set-Cookie"].startswith("__Host-visit=two;")


def test_a_refusal_of_the_page_s_own_door_passes_through() -> None:
    answer = _visitor().delete("/pages/one")
    assert answer.status_code == 405
    assert answer.text == "Method Not Allowed"


@pytest.mark.parametrize("path", ["/private", "/pages", "/pagesandmore", "/other/pages/one"])
def test_a_path_that_is_no_page_and_under_no_prefix_has_nothing(path: str) -> None:
    assert page_kind_request(_scope(path), kind="pages", target="one") == NOTHING_HERE


@pytest.mark.parametrize("path", ["/", "/pages/one", "/private"])
def test_a_publication_without_a_target_has_nothing_published(path: str) -> None:
    assert page_kind_request(_scope(path), kind="pages", target=None) == NOTHING_PUBLISHED


@pytest.mark.parametrize("path", ["/", "/pages/one", "/private"])
def test_a_kind_no_plugin_registers_is_not_served(path: str) -> None:
    assert page_kind_request(_scope(path), kind="boards", target="one") == not_served(501)


def test_the_root_changes_the_path_alone() -> None:
    scope = _scope("/")
    given = _dispatched(scope)
    assert given == {**_scope("/"), "path": "/pages/one", "raw_path": b"/pages/one"}
    assert scope == _scope("/")


def test_a_prefixed_request_is_handed_on_untouched() -> None:
    scope = _scope("/pages/two")
    assert _dispatched(scope) is scope


def test_the_page_s_path_is_percent_encoded_in_the_raw_path_alone() -> None:
    given = _dispatched(_scope("/"), target="50% über")
    assert given["path"] == "/pages/50% über"
    assert given["raw_path"] == b"/pages/50%25%20%C3%BCber"


def test_a_target_holding_a_slash_names_one_segment_of_the_page_s_path() -> None:
    given = _dispatched(_scope("/"), target="a/b")
    assert (given["path"], given["raw_path"]) == ("/pages/a/b", b"/pages/a%2Fb")
    assert _visitor("a/b").get("/").json()["id"] == "a/b"


@pytest.mark.parametrize("path", ["/mount", "/mount/"])
def test_a_mounted_platform_keeps_its_root_path(path: str) -> None:
    given = _dispatched(_scope(path, root_path="/mount"))
    assert (given["path"], given["raw_path"], given["root_path"]) == ("/mount/pages/one", b"/mount/pages/one", "/mount")


def test_a_prefix_is_read_below_the_root_path() -> None:
    scope = _scope("/mount/pages/two", root_path="/mount")
    assert _dispatched(scope) is scope
