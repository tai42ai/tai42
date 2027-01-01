"""Which names and which custom domains a publication may take, and the words of each refusal."""

from __future__ import annotations

import pytest

from tai42_skeleton.operations.errors import BadRequestError, ConflictError
from tai42_skeleton.publications.names import can_be_custom_domain, check_custom_domain, check_name

from .._deployment_settings import set_public_base_url, set_publish_domain, turn_default_database_on

_RULE = (
    "a name is lower-case letters, digits and hyphens, no two in a row, at most 53, a letter or digit first and last"
)


def _deploy(monkeypatch: pytest.MonkeyPatch, *, domain: str | None = None) -> None:
    set_public_base_url(monkeypatch, "https://tai.example.net")
    set_publish_domain(monkeypatch, domain)
    turn_default_database_on(monkeypatch)


@pytest.mark.parametrize("name", ["a", "7", "notes", "my-notes-2", "2-b", "tai", "a" * 53])
def test_a_name_by_the_rule_is_taken(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _deploy(monkeypatch)
    check_name(name)


@pytest.mark.parametrize(
    "name",
    ["", "Notes", "my_notes", "my.notes", "my notes", "-notes", "notes-", "my--notes", "-", "nötes", "a\n", "a" * 54],
)
def test_a_name_off_the_rule_is_refused(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _deploy(monkeypatch)
    with pytest.raises(BadRequestError) as refused:
        check_name(name)
    assert str(refused.value) == _RULE
    assert refused.value.extra == {"field": "name"}


def test_a_name_whose_address_is_the_platforms_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _deploy(monkeypatch, domain="example.net")
    check_name("notes")
    with pytest.raises(ConflictError) as refused:
        check_name("tai")
    assert str(refused.value) == "tai.example.net is the platform's own address"
    assert refused.value.extra == {"field": "name"}


@pytest.mark.parametrize(
    ("domain", "stored"),
    [
        ("www.Example.ORG", "www.example.org"),
        ("example.net", "example.net"),
        ("notpages.example.net", "notpages.example.net"),
        ("board.localhost", "board.localhost"),
    ],
)
def test_a_custom_domain_is_taken_in_lower_case(monkeypatch: pytest.MonkeyPatch, domain: str, stored: str) -> None:
    _deploy(monkeypatch, domain="pages.example.net")
    assert check_custom_domain(domain) == stored


@pytest.mark.parametrize(
    ("domain", "text"),
    [
        ("https://example.org", "https://example.org is not a host name."),
        ("127.0.0.1", "127.0.0.1 is not a host name."),
        ("LocalHost", "localhost is this machine's own name; a custom domain is one others can reach."),
        ("TAI.example.net", "tai.example.net is the platform's own address."),
        (
            "pages.example.net",
            "pages.example.net is the publish domain or under it; a custom domain is a domain of your own.",
        ),
        (
            "a.b.Pages.example.net",
            "a.b.pages.example.net is the publish domain or under it; a custom domain is a domain of your own.",
        ),
    ],
)
def test_a_custom_domain_is_refused_in_its_words(monkeypatch: pytest.MonkeyPatch, domain: str, text: str) -> None:
    _deploy(monkeypatch, domain="pages.example.net")
    with pytest.raises(BadRequestError) as refused:
        check_custom_domain(domain)
    assert str(refused.value) == text
    assert refused.value.extra == {"field": "domain"}


@pytest.mark.parametrize(
    ("host", "can_be"),
    [
        ("www.example.org", True),
        ("board.localhost", True),
        ("localhost", False),
        ("LOCALHOST", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("192.0.2.7", False),
    ],
)
def test_a_host_that_can_be_a_custom_domain(host: str, can_be: bool) -> None:
    assert can_be_custom_domain(host) is can_be


def test_the_platforms_host_is_named_as_such_where_it_is_the_publish_domain_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _deploy(monkeypatch)
    with pytest.raises(BadRequestError, match=r"^tai\.example\.net is the platform's own address\.$"):
        check_custom_domain("tai.example.net")
