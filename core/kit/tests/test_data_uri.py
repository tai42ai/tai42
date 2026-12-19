"""A ``data:`` URI read and built: its declared type, how its content is written, and the content itself."""

from __future__ import annotations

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
