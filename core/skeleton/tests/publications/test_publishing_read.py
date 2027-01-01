"""The publishing facts of a deployment, the addresses it gives, and the refusal while publishing is off."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.publications.publishing_read import (
    PublishingFacts,
    address_of,
    preview_address_of,
    publishing_configured,
    publishing_facts,
    publishing_setting,
    require_publishing,
)

from .._deployment_settings import set_public_base_url, set_publish_domain, turn_default_database_on


@pytest.fixture(autouse=True)
def database_on(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_default_database_on(monkeypatch)


@pytest.mark.parametrize(
    ("base_url", "domain", "facts"),
    [
        (
            "https://tai.example.net",
            None,
            PublishingFacts("tai.example.net", "platform_host", "https", None, "tai.example.net"),
        ),
        ("http://localhost:8000", None, PublishingFacts("localhost", "platform_host", "http", 8000, "localhost")),
        (
            "https://tai.example.net:8443/app",
            "Pages.example.org",
            PublishingFacts("pages.example.org", "setting", "https", 8443, "tai.example.net"),
        ),
        (
            "http://127.0.0.1:8000",
            "pages.example.org",
            PublishingFacts("pages.example.org", "setting", "http", 8000, "127.0.0.1"),
        ),
    ],
    ids=["platform host", "local install", "setting", "setting over an address"],
)
def test_the_facts_in_force(
    monkeypatch: pytest.MonkeyPatch, base_url: str, domain: str | None, facts: PublishingFacts
) -> None:
    set_public_base_url(monkeypatch, base_url)
    set_publish_domain(monkeypatch, domain)
    assert publishing_facts() == facts
    assert publishing_configured()
    require_publishing()


@pytest.mark.parametrize(
    ("base_url", "domain", "address", "preview_address"),
    [
        (
            "https://tai.example.net/app",
            None,
            "https://notes.tai.example.net",
            "https://notes--a1b2c3d4.tai.example.net",
        ),
        ("http://localhost:8000", None, "http://notes.localhost:8000", "http://notes--a1b2c3d4.localhost:8000"),
        (
            "https://tai.example.net:8443",
            "pages.example.org",
            "https://notes.pages.example.org:8443",
            "https://notes--a1b2c3d4.pages.example.org:8443",
        ),
    ],
)
def test_an_address_and_a_preview_address_are_full_urls(
    monkeypatch: pytest.MonkeyPatch, base_url: str, domain: str | None, address: str, preview_address: str
) -> None:
    set_public_base_url(monkeypatch, base_url)
    set_publish_domain(monkeypatch, domain)
    assert address_of("notes") == address
    assert preview_address_of("notes", "a1b2c3d4") == preview_address


@pytest.mark.parametrize(
    ("base_url", "text"),
    [
        (None, "publishing requires TAI_PUBLIC_BASE_URL to be set"),
        (
            "http://127.0.0.1:8000",
            "publishing needs a domain name: 127.0.0.1 is an address; set TAI_PUBLICATIONS_DOMAIN",
        ),
        ("http://[::1]:8000", "publishing needs a domain name: ::1 is an address; set TAI_PUBLICATIONS_DOMAIN"),
    ],
    ids=["base URL unset", "IPv4", "IPv6"],
)
def test_publishing_off_refuses_naming_the_cure(
    monkeypatch: pytest.MonkeyPatch, base_url: str | None, text: str
) -> None:
    set_public_base_url(monkeypatch, base_url)
    set_publish_domain(monkeypatch, None)
    assert not publishing_configured()
    for read in (require_publishing, publishing_facts, lambda: address_of("notes")):
        with pytest.raises(NotSupportedError) as refused:
            read()
        assert (str(refused.value), refused.value.status) == (text, 501)
        assert refused.value.extra == {"code": "publishing-not-configured"}


def test_publishing_is_off_without_the_store_of_the_publications(monkeypatch: pytest.MonkeyPatch) -> None:
    set_public_base_url(monkeypatch, "https://tai.example.net")
    set_publish_domain(monkeypatch, "pages.example.org")
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD")
    assert not publishing_configured()
    assert publishing_setting() == "TAI_DATABASE_DEFAULT_PG_PASSWORD"
    with pytest.raises(NotSupportedError) as refused:
        publishing_facts()
    assert str(refused.value) == "the publication store is not configured: set TAI_DATABASE_DEFAULT_PG_PASSWORD"
    assert refused.value.extra == {"code": "publishing-not-configured"}


def test_the_page_kinds_stand_beside_the_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.publications.kinds import (
        installed_page_kinds,
        register_page_kind,
        reset_page_kind_registry,
    )

    set_public_base_url(monkeypatch, "https://tai.example.net")
    reset_page_kind_registry()
    try:
        for name in ("poll", "board"):
            register_page_kind(SimpleNamespace(name=name))  # pyright: ignore[reportArgumentType]
        require_publishing()
        assert [kind.name for kind in installed_page_kinds()] == ["board", "poll"]
    finally:
        reset_page_kind_registry()
