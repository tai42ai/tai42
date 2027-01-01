"""A deployment that publishes: its hosts, the publications made in it, and the surface before a stand-in platform."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp
from tai42_contract.publications import (
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
    PublishedFiles,
    UploadSource,
)

from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.publications.bodies import content_body, empty_body
from tai42_skeleton.publications.store import PublicationRecord, publication_store
from tai42_skeleton.publications.surface import PublishedSurface

from .._deployment_settings import set_public_base_url, set_publish_domain, turn_default_database_on
from .._fakes.publications_pg import FakePublicationsPg

PLATFORM_HOST = "tai.example.net"
PUBLISH_DOMAIN = "pages.example.net"
#: The answer of the stand-in platform to every request it is handed.
PLATFORM_ANSWER = "the platform"

_NO_SETTINGS = PublicationSettings()


def publish_under(
    monkeypatch: pytest.MonkeyPatch,
    domain: str | None = PUBLISH_DOMAIN,
    *,
    base_url: str | None = f"https://{PLATFORM_HOST}",
    routes: bool = True,
) -> None:
    """Deploy at ``base_url`` with publications under ``domain``, the publications' routes served where ``routes``."""
    set_public_base_url(monkeypatch, base_url)
    set_publish_domain(monkeypatch, domain)
    turn_default_database_on(monkeypatch)
    monkeypatch.setattr(route_registry, "serves_operation", lambda name: routes and name == "get_publishing")


async def made(
    name: str,
    kind: str = "files",
    *,
    content: bool = True,
    settings: PublicationSettings = _NO_SETTINGS,
    **owned: object,
) -> PublicationRecord:
    """The publication ``name``, alice's unless ``owned`` says otherwise, its version 1 with ``content`` or empty."""
    body = empty_body(kind)
    ownership = PublicationOwnership.model_validate({"owner": "alice", **owned})
    return await publication_store().create(name, _with_content(body) if content else body, ownership, settings)


async def publish(name: str, *, live: bool = True) -> PublicationVersionBody:
    """The body of a version of ``name`` just published."""
    body = _with_content((await publication_store().get(name)).live.body)
    await publication_store().publish(name, body, live=live)
    return body


def _with_content(held: PublicationVersionBody) -> PublicationVersionBody:
    return content_body(held, files=PublishedFiles(count=1, bytes=5), source=UploadSource())


def settings_reads(pg: FakePublicationsPg) -> int:
    """How many times a publication's settings row was read by its id."""
    return sum("FROM publication_settings WHERE document_id" in statement for statement in pg.executed)


async def _platform(_request: Request) -> Response:
    return PlainTextResponse(PLATFORM_ANSWER)


PLATFORM = Starlette(routes=[Route("/{path:path}", _platform, methods=["GET", "POST"])])


def visitor(host: str, *, platform: ASGIApp = PLATFORM) -> httpx.AsyncClient:
    """A client whose every request carries ``Host: host`` to the surface before ``platform``."""
    transport = httpx.ASGITransport(PublishedSurface(platform))
    return httpx.AsyncClient(transport=transport, base_url="http://visited", headers={"Host": host})
