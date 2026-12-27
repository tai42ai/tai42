"""A ``data:`` URI read and built: its declared type, how its content is written, and the content itself."""

from __future__ import annotations

import base64

import pytest

from tai42_kit.data_uri import data_uri, data_uri_type, is_data_uri, read_data_uri


@pytest.mark.parametrize(
    ("uri", "declared"),
    [
        ("data:image/png;base64,eA==", "image/png"),
        ("data:image/svg+xml;charset=utf-8,x", "image/svg+xml"),
        ("data:text/plain,a;b", "text/plain"),
        ("data:;base64,eA==", None),
        ("data:,x", None),
        ("DATA:image/png;base64,eA==", "image/png"),
    ],
)
def test_a_data_uris_type_is_its_declared_one_without_parameters(uri: str, declared: str | None) -> None:
    assert is_data_uri(uri)
    assert data_uri_type(uri) == declared
    assert read_data_uri(uri).mime == declared


@pytest.mark.parametrize("uri", ["https://example.com/a.png", "data/a.png", ""])
def test_a_uri_of_another_scheme_declares_no_type_and_is_not_read(uri: str) -> None:
    assert not is_data_uri(uri)
    assert data_uri_type(uri) is None
    with pytest.raises(ValueError, match="not a data: URI"):
        read_data_uri(uri)


@pytest.mark.parametrize(
    ("uri", "content"),
    [
        ("data:image/png;base64,eA==", b"x"),
        ("data:image/png;name=a.png;base64,eA==", b"x"),
        ("data:image/png;base64;name=a.png,eA==", b"eA=="),
        ("data:text/plain,a%20b,c", b"a b,c"),
        ("DATA:text/plain;base64,eA==", b"x"),
    ],
)
def test_the_content_is_base64_only_where_that_is_the_last_parameter(uri: str, content: bytes) -> None:
    assert read_data_uri(uri).content() == content


@pytest.mark.parametrize("content", [b"\xfb\xff\xfe image", bytes(range(256)), b"\xff", b"\xff\xef", b""])
def test_the_content_is_the_bytes_the_sender_encoded_in_either_alphabet(content: bytes) -> None:
    standard, url_safe = base64.b64encode(content).decode(), base64.urlsafe_b64encode(content).decode()
    for payload in (standard, url_safe, url_safe.rstrip("="), f"{standard[:4]}\r\n{standard[4:]}"):
        assert read_data_uri(f"data:image/png;base64,{payload}").content() == content


@pytest.mark.parametrize("payload", ["not*base64", "eA==eA==", "e", "e%41", "\u00e9A=="])
def test_a_payload_that_is_not_base64_is_refused(payload: str) -> None:
    with pytest.raises(ValueError, match="data: URI payload is not base64"):
        read_data_uri(f"data:image/png;base64,{payload}").content()


def test_the_media_type_keeps_its_parameters() -> None:
    assert read_data_uri("data:image/png;name=a.png;base64,eA==").media_type == "image/png;name=a.png"


def test_a_uri_without_its_comma_is_refused() -> None:
    assert data_uri_type("data:image/png;base64") == "image/png"
    with pytest.raises(ValueError, match="missing ','"):
        read_data_uri("data:image/png;base64")


def test_a_built_uri_is_read_back() -> None:
    uri = data_uri(b"\x89PNG", "image/png")
    assert uri == "data:image/png;base64,iVBORw=="
    assert (read_data_uri(uri).content(), read_data_uri(uri).mime) == (b"\x89PNG", "image/png")
