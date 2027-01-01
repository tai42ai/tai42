"""What passes as a host name, and what is an address."""

from __future__ import annotations

import pytest

from tai42_skeleton.publications.host_names import is_host_name, is_ip_literal

_LONGEST_LABEL = "a" * 63
_LONGEST_NAME = ".".join([_LONGEST_LABEL] * 3 + ["a" * 61])


@pytest.mark.parametrize(
    "value",
    [
        "example.org",
        "www.Example.org",
        "localhost",
        "1.example.org",
        "a--b.example",
        "xn--hst-ula.example",
        f"{_LONGEST_LABEL}.example",
        _LONGEST_NAME,
    ],
)
def test_a_host_name(value: str) -> None:
    assert is_host_name(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        ".",
        "example.org.",
        ".example.org",
        "a..b",
        "-a.example",
        "a-.example",
        "a_b.example",
        "a b.example",
        "example.org\n",
        "hôst.example",
        "\u212aelvin.example",
        "https://example.org",
        "example.org:443",
        "example.org/x",
        "*.example.org",
        f"{_LONGEST_LABEL}a.example",
        f"{_LONGEST_NAME}a",
        "127.0.0.1",
        "127.1",
        "0x7f.0x1",
        "::1",
        "[::1]",
    ],
)
def test_no_host_name(value: str) -> None:
    assert not is_host_name(value)


@pytest.mark.parametrize(
    ("host", "literal"), [("127.0.0.1", True), ("::1", True), ("localhost", False), ("a.b", False)]
)
def test_an_ip_literal(host: str, literal: bool) -> None:
    assert is_ip_literal(host) is literal
