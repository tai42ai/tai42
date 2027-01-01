"""``forwarded_origin``: the forwarded headers where a proxy set them, else the request's own scheme and host."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from tai42_kit.net import forwarded_origin


@dataclass(frozen=True)
class _Url:
    scheme: str = "http"


@dataclass(frozen=True)
class _Request:
    headers: dict[str, str]
    url: _Url = field(default_factory=_Url)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param({"host": "internal:8000"}, ("http", "internal:8000"), id="its-own"),
        pytest.param(
            {"host": "internal:8000", "x-forwarded-proto": "https", "x-forwarded-host": "public.example"},
            ("https", "public.example"),
            id="forwarded",
        ),
        pytest.param(
            {"x-forwarded-proto": "https, http", "x-forwarded-host": " public.example , proxy.internal"},
            ("https", "public.example"),
            id="first-of-a-list",
        ),
        pytest.param({"host": "internal", "x-forwarded-proto": "https"}, ("https", "internal"), id="scheme-alone"),
        pytest.param({}, ("http", None), id="no-host"),
    ],
)
def test_the_origin_is_the_one_seen_from_outside_the_proxy(headers: dict[str, str], expected: tuple[str, str | None]):
    assert forwarded_origin(_Request(headers)) == expected
