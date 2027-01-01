"""The front door's question before it gets a certificate: 200 for a custom domain that is served, else 404."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.publications import PublicationOwnership, PublicationSettings

from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.middleware.rate_limit import _project_family
from tai42_skeleton.publications.bodies import empty_body
from tai42_skeleton.publications.store import publication_store
from tai42_skeleton.routers.publications import tls_ask

from .._deployment_settings import set_public_base_url, turn_default_database_on
from .._http_requests import http_request

_DOMAIN = "notes.example.org"


@pytest.fixture(autouse=True)
def publishing_on(monkeypatch: pytest.MonkeyPatch, publications_pg: object) -> Iterator[None]:
    turn_default_database_on(monkeypatch)
    set_public_base_url(monkeypatch, "https://platform.example")
    yield
    monkeypatch.undo()
    set_public_base_url(monkeypatch, None)


async def _made(*, enabled: bool = True) -> None:
    ownership = PublicationOwnership(owner="alice", enabled=enabled)
    await publication_store().create("notes", empty_body("files"), ownership, PublicationSettings(domain=_DOMAIN))


async def _asked(query: str) -> tuple[int, bytes]:
    answer = await tls_ask(http_request(path="/api/publishing/tls-ask", query=query))
    return answer.status_code, bytes(answer.body)


@pytest.mark.parametrize("domain", [_DOMAIN, "Notes.Example.ORG"])
async def test_the_custom_domain_of_an_enabled_publication_is_served(domain: str) -> None:
    await _made()
    assert await _asked(f"domain={domain}") == (200, b"")


@pytest.mark.parametrize("query", ["domain=other.example.org", "domain=notes.platform.example", "domain=", ""])
async def test_any_other_host_is_not_served(query: str) -> None:
    await _made()
    assert await _asked(query) == (404, b"")


async def test_the_domain_of_a_disabled_publication_is_not_served() -> None:
    await _made(enabled=False)
    assert await _asked(f"domain={_DOMAIN}") == (404, b"")


async def test_no_domain_is_served_while_publishing_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    await _made()
    set_public_base_url(monkeypatch, None)
    assert await _asked(f"domain={_DOMAIN}") == (404, b"")


def test_the_question_is_public_and_counted_with_the_publishing_family() -> None:
    [route] = [meta for meta in load_all_routes() if meta.path == "/api/publishing/tls-ask"]
    assert (route.authed, _project_family(route).family) == (False, "publishing")
