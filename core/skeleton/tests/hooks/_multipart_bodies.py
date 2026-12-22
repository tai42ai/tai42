"""Multipart request bodies split on one boundary, and the content type that names it."""

from __future__ import annotations

MULTIPART_CONTENT_TYPE = "multipart/form-data; boundary=xyz"


def multipart_body(*parts: bytes) -> bytes:
    """A multipart body holding ``parts`` in order, split on the boundary :data:`MULTIPART_CONTENT_TYPE` names."""
    return b"".join(b"--xyz\r\n" + part + b"\r\n" for part in parts) + b"--xyz--\r\n"


FIELD_PART = b'Content-Disposition: form-data; name="note"\r\n\r\nhello'
FILE_PART = b'Content-Disposition: form-data; name="doc"; filename="a.txt"\r\nContent-Type: text/plain\r\n\r\nbytes'
MULTIPART_WITH_FILE = multipart_body(FIELD_PART, FILE_PART)
