"""The one canonical form + validator for a subject's BCP 47 locale, and the carriers
(:class:`Person`, :class:`SubjectCandidates`) that store it canonically or explicitly absent."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from tai42_contract.conversations import Person, PersonAddress
from tai42_contract.locale import (
    InvalidLocaleError,
    accept_language_locale,
    canonical_locale,
    locale_fallback_chain,
    normalize_optional_locale,
)
from tai42_contract.states import SubjectCandidates


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("he-il", "he-IL"),
        ("EN", "en"),
        ("zh-hant-tw", "zh-Hant-TW"),
        ("pt-BR", "pt-BR"),
        ("  he  ", "he"),
        ("en-US-u-hc-h12", "en-US"),
        ("en-x-private", "en"),
        ("EN-us-U-HC-h12-X-a-b", "en-US"),
        ("de-t-en-u-co-phonebk", "de"),
        ("sr-latn-x-1", "sr-Latn"),
    ],
)
def test_canonical_locale_normalizes(raw: str, expected: str) -> None:
    assert canonical_locale(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not a locale!",
        "e",
        "-he",
        "he-",
        "toolongsubtag9",
        "en-u",
        "en-US-x",
        "en-u-x-private",
        "en-u-h-hc",
        "x-private",
        "u-hc-h12",
        "en-US\n-x-a",
    ],
)
def test_canonical_locale_rejects_malformed(bad: str) -> None:
    with pytest.raises(InvalidLocaleError):
        canonical_locale(bad)


def test_normalize_optional_passes_none_through() -> None:
    assert normalize_optional_locale(None) is None
    assert normalize_optional_locale("he-il") == "he-IL"


@pytest.mark.parametrize(
    ("tag", "chain"),
    [("de", ("de",)), ("de-CH", ("de-CH", "de")), ("zh-Hant-TW", ("zh-Hant-TW", "zh-Hant", "zh"))],
)
def test_locale_fallback_chain_drops_one_subtag_at_a_time(tag: str, chain: tuple[str, ...]) -> None:
    assert locale_fallback_chain(tag) == chain


def _address() -> PersonAddress:
    return PersonAddress(door="api:conversations-messages", routes=["r"], address="x", linked_at=datetime.now(UTC))


def _person(locale: str | None) -> Person:
    return Person(
        person_id="p",
        target_kind="tool",
        target_name="t",
        created_at=datetime.now(UTC),
        addresses=[_address()],
        locale=locale,
    )


def test_person_stores_locale_canonically_or_absent() -> None:
    assert _person(locale="He-il").locale == "he-IL"
    assert _person(locale=None).locale is None


def test_subject_candidates_stores_locales_canonically_in_order_or_none_known() -> None:
    candidates = SubjectCandidates(target_kind="tool", target_name="t", locales=("he-il", "he", "FR"))
    assert candidates.locales == ("he-IL", "he", "fr")
    assert SubjectCandidates(target_kind="tool", target_name="t").locales == ()
    with pytest.raises(ValidationError, match="not a well-formed BCP 47 language tag"):
        SubjectCandidates(target_kind="tool", target_name="t", locales=("not a locale",))


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("he-IL,he;q=0.9,en;q=0.8", "he-IL"),
        ("pt-br", "pt-BR"),
        ("en-US", "en-US"),
    ],
)
def test_the_top_accept_language_range_is_the_request_s_locale(header: str, expected: str) -> None:
    assert accept_language_locale({"accept-language": header}) == expected


@pytest.mark.parametrize("header", [None, "", "*", "not a locale!"])
def test_a_missing_wildcard_or_malformed_accept_language_is_no_locale(header: str | None) -> None:
    assert accept_language_locale({} if header is None else {"accept-language": header}) is None
