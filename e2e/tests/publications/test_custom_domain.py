"""A publication's custom domain: it serves the live version beside the publication's own address from its save on, the
front door is told of it, and a host that is the platform's, no name or taken is refused."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.publications import (
    NOTHING_HERE,
    PUBLISHING_PATH,
    assert_page,
    create_publication,
    publication_name,
    publication_path,
    publish_upload,
    save_settings,
    visit,
)
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing

pytestmark = pytest.mark.needs("kind:publishing", "kind:storage", "setting:seeded-access-control")

_FILES = {"index.html": b"<p>at two addresses</p>"}

#: A path the platform answers at every host of its own, and no publication here holds.
_HEALTH = "/health"


async def _tls_ask(stack: TaiStack, domain: str) -> tuple[int, bytes]:
    """The answer, its status and its body, to a front door that asks for a certificate of ``domain``."""
    asked = await ApiClient(stack.origin()).request_raw("GET", f"{PUBLISHING_PATH}/tls-ask?domain={domain}")
    return asked.status_code, asked.content


def _assert_the_platform_answers(health: httpx.Response) -> None:
    assert (health.status_code, health.text) == (200, "OK")


async def test_a_saved_domain_serves_at_once_beside_the_address_until_it_is_cleared(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    address = (await publish_upload(api, name, _FILES, kind="files"))["address"]
    domain = f"{name}.localhost"
    assert await _tls_ask(sessions_stack, domain) == (404, b"")
    _assert_the_platform_answers(await visit(sessions_stack, f"https://{domain}{_HEALTH}"))

    saved = await save_settings(api, name, domain=domain.upper())
    assert saved["domain"] == domain
    for url in (f"https://{domain}", address):
        served = await visit(sessions_stack, url)
        assert (served.status_code, served.content) == (200, _FILES["index.html"])
    assert_page(await visit(sessions_stack, f"https://{domain}{_HEALTH}"), NOTHING_HERE)
    assert await _tls_ask(sessions_stack, domain) == (200, b"")

    assert (await save_settings(api, name, domain=None))["domain"] is None
    assert await _tls_ask(sessions_stack, domain) == (404, b"")
    _assert_the_platform_answers(await visit(sessions_stack, f"https://{domain}{_HEALTH}"))
    assert (await visit(sessions_stack, address)).content == _FILES["index.html"]


async def test_a_disabled_publication_s_domain_answers_nothing_and_gets_no_certificate(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    domain = f"{name}.localhost"
    await publish_upload(api, name, _FILES, kind="files")
    await save_settings(api, name, domain=domain)

    await act_on_team_thing(sessions_stack.api(), "publications", name, "disable")
    assert_page(await visit(sessions_stack, f"https://{domain}"), NOTHING_HERE)
    assert await _tls_ask(sessions_stack, domain) == (404, b"")
    await act_on_team_thing(sessions_stack.api(), "publications", name, "enable")
    assert (await visit(sessions_stack, f"https://{domain}")).content == _FILES["index.html"]
    assert await _tls_ask(sessions_stack, domain) == (200, b"")


async def test_the_platform_s_host_the_publish_domain_and_a_label_under_it_are_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    created = await create_publication(api, name, "files")
    publishing = await api.get(PUBLISHING_PATH)
    host = publishing["platform_host"]
    # With no publish domain of its own, the deployment publishes under the platform's host: one name is both.
    assert (publishing["source"], publishing["domain"]) == ("platform_host", host)
    label = f"{publication_name(uniq)}.{host}"
    refusals = {
        host: f"{host} is the platform's own address.",
        label: f"{label} is the publish domain or under it; a custom domain is a domain of your own.",
    }
    for domain, text in refusals.items():
        refused = await refusal_of(api, "PUT", publication_path(name, "/settings"), json={"domain": domain})
        assert refused == (400, text)
    assert (await api.get(publication_path(name)))["settings"] == created["settings"]


@pytest.mark.parametrize(
    ("domain", "text"),
    [
        ("localhost", "localhost is this machine's own name; a custom domain is one others can reach."),
        ("127.0.0.1", "127.0.0.1 is not a host name."),
        ("https://example.org", "https://example.org is not a host name."),
    ],
    ids=["loopback", "address", "url"],
)
async def test_a_loopback_host_and_what_is_no_host_name_are_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str], domain: str, text: str
) -> None:
    api = person(sessions_stack, uniq)
    name = publication_name(uniq)
    await create_publication(api, name, "files")
    refused = await refusal_of(api, "PUT", publication_path(name, "/settings"), json={"domain": domain})
    assert refused == (400, text)


async def test_a_domain_another_publication_holds_is_refused_and_stays_its_holder_s(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    holder, name = publication_name(uniq), publication_name(uniq)
    domain = f"{holder}.localhost"
    holding = person(sessions_stack, uniq)
    await publish_upload(holding, holder, _FILES, kind="files")
    await save_settings(holding, holder, domain=domain)

    api = person(sessions_stack, uniq)
    await create_publication(api, name, "files")
    refused = await refusal_of(api, "PUT", publication_path(name, "/settings"), json={"domain": domain})
    assert refused == (409, f"{domain} is the custom domain of another publication.")
    assert (await visit(sessions_stack, f"https://{domain}")).content == _FILES["index.html"]
