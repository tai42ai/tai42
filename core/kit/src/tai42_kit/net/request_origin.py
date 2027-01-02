"""The public scheme and host of an inbound request that came through a proxy.

The request is typed by minimal local protocols that declare only what the reader uses, so the kit
needs no starlette runtime dependency.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol


class _Url(Protocol):
    @property
    def scheme(self) -> str: ...


class _AddressedRequest(Protocol):
    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def url(self) -> _Url: ...


def forwarded_origin(request: _AddressedRequest) -> tuple[str, str | None]:
    """The scheme and host ``request`` was sent to, as seen from outside the proxy.

    Each is the first value of ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` where the header is there,
    else the request's own scheme and ``Host`` header; the host is ``None`` where the request carries
    neither. The forwarded headers are read with no check of who set them.
    """
    proto_header = request.headers.get("x-forwarded-proto")
    scheme = proto_header.split(",")[0].strip() if proto_header else request.url.scheme
    host_header = request.headers.get("x-forwarded-host") or request.headers.get("host")
    return scheme, host_header.split(",")[0].strip() if host_header else None
