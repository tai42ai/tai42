"""The published surface: the app before the platform's own, answering the hosts publications stand at.

A request at any other host reaches the platform as it came. Of a published host's requests, only
one a page kind dispatches, and a WebSocket to anything but an app, reaches the platform; the rest are
answered here, charged to one family and held to the deployment's body bound.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Final

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from tai42_skeleton.access_control.path_canon import decoded_request_path
from tai42_skeleton.app.sub_mcp_lifespan import app_whose_lifespan_runs
from tai42_skeleton.middleware.body_limit import call_with_body_bound
from tai42_skeleton.middleware.rate_limit import charge_family
from tai42_skeleton.publications.app_door import serve_app
from tai42_skeleton.publications.app_runtime import lane_version
from tai42_skeleton.publications.bodies import APP_KIND
from tai42_skeleton.publications.files_door import serve_files
from tai42_skeleton.publications.host_match import PublishedVersion, published_at
from tai42_skeleton.publications.kinds import PLATFORM_KINDS
from tai42_skeleton.publications.page_kind_door import page_kind_request
from tai42_skeleton.publications.settings_store import PublicationSettingsRow, publication_settings_store
from tai42_skeleton.publications.tools_door import run_published_tool
from tai42_skeleton.publications.visitor_pages import NOTHING_HERE, VisitorCase, not_served, visitor_page
from tai42_skeleton.settings.body_limit import body_limit_settings

#: The family every request the surface answers itself is charged to.
_RATE_LIMIT_FAMILY: Final = "published"
#: The paths of every published host that are the platform's, never a publication's.
_RESERVED_PREFIX: Final = "/_tai42/"
_TOOLS_PREFIX: Final = f"{_RESERVED_PREFIX}tools/"

# What a door gives is the answer, run on the request's own channels.
_Door = Callable[[Request], Awaitable[ASGIApp]]


class PublishedSurface:
    """The ASGI app that serves the publications at their hosts and hands ``platform`` every other request."""

    def __init__(self, platform: ASGIApp) -> None:
        """Stand before ``platform``, naming the app whose lifespan runs it as ``mcp_lifespan_app``."""
        self._platform = platform
        self.mcp_lifespan_app = app_whose_lifespan_runs(platform)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a request at a published host; anything else is the platform's."""
        published = await published_at(_host(scope)) if scope["type"] in ("http", "websocket") else None
        if scope["type"] == "websocket" and _is_app(published):
            await _refuse_websocket(scope, receive, send)
            return
        if published is None or scope["type"] == "websocket":
            await self._platform(scope, receive, send)
            return
        answer = await _answer_of(scope, published)
        if callable(answer):
            await _answer_bounded(answer, scope, receive, send)
        else:
            await self._platform(answer, receive, send)


def _host(scope: Scope) -> str:
    """The request's ``Host`` in lower case, its port removed."""
    return Headers(scope=scope).get("host", "").partition(":")[0].lower()


def _is_app(published: PublishedVersion | VisitorCase | None) -> bool:
    return isinstance(published, PublishedVersion) and published.body.kind == APP_KIND


async def _answer_of(scope: Scope, published: PublishedVersion | VisitorCase) -> _Door | Scope:
    """The door that answers the request, or the request a page kind hands the platform."""
    if isinstance(published, VisitorCase):
        return _page_door(published)
    path = decoded_request_path(scope)
    if path.startswith(_RESERVED_PREFIX):
        return partial(_reserved_door, path=path, published=published)
    if _is_app(published):
        return partial(_app_door, published=published)
    kind = published.body.kind
    if kind in PLATFORM_KINDS:
        return partial(serve_files, body=published.body)
    row = await _settings_of(published)
    request = page_kind_request(scope, kind=kind, target=row.settings.target)
    return _page_door(request) if isinstance(request, VisitorCase) else request


async def _settings_of(published: PublishedVersion) -> PublicationSettingsRow:
    """The publication's settings, read here where finding the version did not read them."""
    if published.settings is not None:
        return published.settings
    return await publication_settings_store().get(published.record.document_id)


def _page_door(case: VisitorCase) -> _Door:
    async def door(_request: Request) -> Response:
        return visitor_page(case)

    return door


async def _app_door(_request: Request, *, published: PublishedVersion) -> ASGIApp:
    """The app's own answer: its live version runs on the live lane, its version under test on the test lane."""
    record = published.record
    lane = "live" if published.number == record.live.version else "test"
    row = await _settings_of(published)
    app = lane_version(record, row.settings, lane, number=published.number, body=published.body)
    return partial(serve_app, app=app)


async def _reserved_door(request: Request, *, path: str, published: PublishedVersion) -> Response:
    """The answer at a path of the platform's: a call of one of the publication's tools, or nothing."""
    tool = path.removeprefix(_TOOLS_PREFIX)
    if not path.startswith(_TOOLS_PREFIX) or not tool or "/" in tool:
        return visitor_page(NOTHING_HERE)
    if request.method != "POST":
        return visitor_page(not_served(405), headers={"Allow": "POST"})
    row = await _settings_of(published)
    return await run_published_tool(request, tool, record=published.record, tools=row.settings.tools)


async def _answer_bounded(door: _Door, scope: Scope, receive: Receive, send: Send) -> None:
    """Answer with ``door`` a client within its budget whose body is within the bound."""
    refusal = await charge_family(scope, _RATE_LIMIT_FAMILY)
    if refusal is not None:
        await refusal(scope, receive, send)
        return

    async def answer(scope: Scope, receive: Receive, send: Send) -> None:
        respond = await door(Request(scope, receive))
        await respond(scope, receive, send)

    await call_with_body_bound(
        answer,
        scope,
        receive,
        send,
        cap=body_limit_settings().max_body_bytes,
        refusal=partial(visitor_page, not_served(413)),
    )


async def _refuse_websocket(scope: Scope, receive: Receive, send: Send) -> None:
    """Answer a WebSocket's opening request, before any accept, as an app's door answers an ``Upgrade``."""
    # The scope names no method: the opening request is always a GET.
    refusal = await charge_family({**scope, "method": "GET"}, _RATE_LIMIT_FAMILY)
    await (refusal or visitor_page(not_served(501)))(scope, receive, send)


__all__ = ["PublishedSurface"]
