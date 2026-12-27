"""The one reader and builder of a ``data:`` URI: ``data:[<media type>][;base64],<payload>``."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes, urlsplit

_BASE64_MARK = ";base64"


@dataclass(frozen=True)
class DataUri:
    """A ``data:`` URI's parts: its media type as written, parameters included, and its payload."""

    media_type: str
    is_base64: bool
    payload: str

    @property
    def mime(self) -> str | None:
        """The type declared, its parameters left out; ``None`` where none is."""
        return _type_of(self.media_type)

    def content(self) -> bytes:
        """The bytes the payload holds; a base64 one, in either alphabet, that is not base64 raises ``ValueError``."""
        if not self.is_base64:
            return unquote_to_bytes(self.payload)
        payload = "".join(self.payload.split()).replace("-", "+").replace("_", "/")
        try:
            # The URL-safe form commonly leaves its padding out.
            return base64.b64decode(payload + "=" * (-len(payload) % 4), validate=True)
        except ValueError as exc:
            raise ValueError(f"data: URI payload is not base64: {exc}") from exc


def is_data_uri(uri: str) -> bool:
    """Whether ``uri`` is of the ``data`` scheme, in any case."""
    return urlsplit(uri).scheme == "data"


def read_data_uri(uri: str) -> DataUri:
    """The parts of a ``data:`` URI; a URI of another scheme, or one without its ``,``, raises ``ValueError``.

    The payload is base64 where ``;base64`` ends the header, percent-encoded otherwise.
    """
    if not is_data_uri(uri):
        raise ValueError(f"not a data: URI: {uri[:64]!r}")
    header, comma, payload = _after_scheme(uri).partition(",")
    if not comma:
        raise ValueError(f"Malformed data URI (missing ','): {uri[:64]!r}")
    return DataUri(
        media_type=header.removesuffix(_BASE64_MARK), is_base64=header.endswith(_BASE64_MARK), payload=payload
    )


def data_uri_type(uri: str) -> str | None:
    """The type a ``data:`` URI declares, its parameters left out; ``None`` for none, and for another scheme."""
    return _type_of(_after_scheme(uri).partition(",")[0]) if is_data_uri(uri) else None


def data_uri(data: bytes, mime: str) -> str:
    """The base64 ``data:`` URI of ``data``, its type ``mime``."""
    return f"data:{mime}{_BASE64_MARK},{base64.b64encode(data).decode('ascii')}"


def _after_scheme(uri: str) -> str:
    return uri.partition(":")[2]


def _type_of(media_type: str) -> str | None:
    return media_type.partition(";")[0] or None


__all__ = ["DataUri", "data_uri", "data_uri_type", "is_data_uri", "read_data_uri"]
