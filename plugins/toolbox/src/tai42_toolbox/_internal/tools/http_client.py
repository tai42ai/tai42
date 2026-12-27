"""Request execution for the ``request`` tool, backed by tai42-kit's pooled curl client.

Reaches http and https addresses only, serializes a curl response to a plain dict, decodes
bodies against the declared charset, and — when the SSRF guard is on — holds curl to the
validated address and streams the body under the size cap. Needs the ``http`` extra;
missing it raises a loud install hint at import.
"""

from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from email.message import Message
from email.utils import collapse_rfc2231_value
from typing import Any, cast
from urllib.parse import urljoin, urlparse

try:
    from curl_cffi import CurlHttpVersion, CurlOpt, ffi, lib
    from tai42_kit.clients.impl.curl import CurlClient
except ImportError as exc:
    raise ImportError(
        "tai42-toolbox 'http' tool requires the 'http' optional dependency "
        "(tai42-kit[curl]). "
        "Install it with: pip install 'tai42-toolbox[http]'"
    ) from exc

from pydantic import AnyHttpUrl, ValidationError
from tai42_contract.app import tai42_app
from tai42_kit.logging import redact_url_userinfo
from tai42_kit.net import url_guard

# Body fields (``content``/``text``) are set explicitly so the streaming path can supply an already-read body.
_RESPONSE_FIELDS = (
    "url",
    "status_code",
    "reason",
    "ok",
    "encoding",
    "charset",
    "charset_encoding",
    "primary_ip",
    "primary_port",
    "local_ip",
    "local_port",
    "redirect_count",
    "redirect_url",
    "download_size",
    "upload_size",
    "header_size",
    "request_size",
    "response_size",
)


_HTTP_VERSION_NAMES: dict[int, str] = {
    CurlHttpVersion.V1_0: "HTTP/1.0",
    CurlHttpVersion.V1_1: "HTTP/1.1",
    CurlHttpVersion.V2_0: "HTTP/2",
    CurlHttpVersion.V3: "HTTP/3",
}


def _declared_charset(resp: Any) -> str | None:
    """The ``charset`` parameter of the response's ``Content-Type``, or ``None`` when it names none."""
    header = Message()
    header["Content-Type"] = resp.headers.get("Content-Type") or ""
    charset = header.get_param("charset")
    return collapse_rfc2231_value(charset) if charset else None


def _decode_body(body: bytes, resp: Any) -> str:
    """Decode ``body`` to text using the response's declared charset.

    Falls back through the default encoding to UTF-8, always replacing undecodable bytes. A codec
    that is unknown or cannot decode is passed over, so a bad ``Content-Type`` never raises.
    """
    for label in (_declared_charset(resp), resp.encoding):
        if not label:
            continue
        try:
            return body.decode(label, errors="replace")
        except (LookupError, UnicodeError):
            continue
    return body.decode("utf-8", errors="replace")


def _serialize_response(
    resp: Any,
    body: bytes | None = None,
    elapsed: float | None = None,
    download_size: int | None = None,
    response_size: int | None = None,
) -> dict[str, Any]:
    """Serialize a curl response to a plain dict.

    When ``body`` is given (the streaming path), ``content``/``text`` come from it, and the
    passed ``elapsed``/``download_size``/``response_size`` override curl's metrics (which reflect
    only time-to-first-byte). Otherwise body and metrics are read from the response directly.
    """
    data = {field: value for field in _RESPONSE_FIELDS if (value := getattr(resp, field, None)) is not None}
    if (http_version := _HTTP_VERSION_NAMES.get(getattr(resp, "http_version", 0))) is not None:
        data["http_version"] = http_version
    if (declared := _declared_charset(resp)) is not None:
        data.update(encoding=declared, charset=declared, charset_encoding=declared)
    content = resp.content if body is None else body
    data["content"] = content
    data["text"] = _decode_body(content, resp)
    if download_size is not None:
        data["download_size"] = download_size
    if response_size is not None:
        data["response_size"] = response_size
    data.update(
        {
            "headers": dict(resp.headers),
            "cookies": dict(resp.cookies),
            "history": [r.url for r in resp.history],
            "elapsed": elapsed if elapsed is not None else resp.elapsed.total_seconds(),
        }
    )
    return data


def _lookup_name(host: str) -> str:
    """The name looked up for ``host``: one with non-ASCII letters in its encoded (``xn--``) form."""
    if host.isascii():
        return host
    try:
        encoded = AnyHttpUrl(f"http://{host}/").host
    except ValidationError as exc:
        raise url_guard.UrlGuardError(f"SSRF guard: not a host name: {host!r}") from exc
    return cast("str", encoded)


async def _validate_proxies(params: dict[str, Any]) -> list[str]:
    """Resolve and validate every proxy host in ``params``, returning the curl ``--resolve`` pins.

    The pins hold each proxy to its validated address.
    A proxy carried as ``proxy`` (URL) or ``proxies`` (scheme-to-URL map) is caller-supplied,
    so each host is resolved and validated (a rejected host raises ``UrlGuardError``) and pinned
    with a ``host:port:address`` entry — closing DNS-rebinding on the proxy hop, since validation
    alone leaves curl free to re-resolve at connect. Port is from the URL or the scheme default
    (https 443, socks 1080, else 80).
    """
    proxy_urls: list[str] = []
    proxies = params.get("proxies")
    if isinstance(proxies, dict):
        proxy_urls.extend(value for value in proxies.values() if value)
    proxy = params.get("proxy")
    if proxy:
        proxy_urls.append(proxy)
    pins: list[str] = []
    for proxy_url in proxy_urls:
        parsed = urlparse(proxy_url)
        proxy_host = parsed.hostname
        if not proxy_host:
            raise url_guard.UrlGuardError(
                f"SSRF guard: proxy URL has no host to check: {redact_url_userinfo(proxy_url)!r}"
            )
        scheme = parsed.scheme.lower()
        if scheme.startswith("socks"):
            default_port = 1080
        elif scheme == "https":
            default_port = 443
        else:
            default_port = 80
        # Read the port before resolving so a malformed one fails fast with a domain-specific error.
        try:
            explicit_port = parsed.port
        except ValueError as exc:
            raise url_guard.UrlGuardError(
                f"SSRF guard: proxy URL has an out-of-range port: {redact_url_userinfo(proxy_url)!r}"
            ) from exc
        proxy_port = explicit_port or default_port
        proxy_name = _lookup_name(proxy_host)
        validated_ip = await url_guard.resolve_and_validate(proxy_name)
        pins.append(_resolve_pin_entry(proxy_name, proxy_port, validated_ip))
    return pins


def _resolve_pin_entry(host: str, port: int, validated_ip: str) -> str:
    """Build curl's ``--resolve`` entry pinning ``host:port`` to the validated address.

    An IPv6 literal on either side is bracketed so its colons don't collide with the triple's separators.
    """
    pinned_host = f"[{host}]" if ":" in host else host
    pinned_ip = f"[{validated_ip}]" if ":" in validated_ip else validated_ip
    return f"{pinned_host}:{port}:{pinned_ip}"


# libcurl reads a connect-to list for as long as a transfer runs. A cancelled call can leave its
# transfer running, but no transfer outlives its session, so each session keeps the lists it used,
# one per address.
_connect_to_lists: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()


def _connect_to(session: Any, validated_ip: str) -> Any:
    """Curl's connect-to list that sends every connection of a transfer to ``validated_ip``, at the URL's port."""
    lists = _connect_to_lists.setdefault(session, {})
    if validated_ip not in lists:
        address = f"[{validated_ip}]" if ":" in validated_ip else validated_ip
        lists[validated_ip] = ffi.gc(lib.curl_slist_append(ffi.NULL, f"::{address}:".encode()), lib.curl_slist_free_all)
    return lists[validated_ip]


# A pooled ``CurlClient`` shares one ``AsyncSession``, its cookies and its curl options across
# same-``session_key`` callers, and curl reads them only after an await inside ``request``;
# concurrent same-key requests would race on the shared options, unpinning a host and reopening
# DNS-rebinding, and one's answer would set cookies another had cleared. A per-``session_key``
# lock held across [clear cookies + set options + request + read body] serializes them.
# The registry is keyed by running loop (an ``asyncio.Lock`` binds to its first loop). Each entry
# is a mutable ``[lock, refcount]`` evicted the moment the refcount hits zero, so the map shrinks
# to empty when idle.
_session_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, list[Any]]] = weakref.WeakKeyDictionary()


@asynccontextmanager
async def _session_guard(session_key: str) -> AsyncIterator[None]:
    """Serialize same-``session_key`` requests on the current loop under a refcounted lock.

    The lock is evicted once no holder or waiter references it.
    Refcount mutations are synchronous (no await between check and mutate), so concurrent guards
    for one key cannot interleave their bookkeeping.
    """
    loop = asyncio.get_running_loop()
    locks = _session_locks.get(loop)
    if locks is None:
        locks = {}
        _session_locks[loop] = locks
    entry = locks.get(session_key)
    if entry is None:
        entry = [asyncio.Lock(), 0]
        locks[session_key] = entry
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            locks.pop(session_key, None)


async def _send(
    session: Any, url: str, method: str, curl_options: dict[CurlOpt, Any], request_params: dict[str, Any]
) -> Any:
    """Send one request with ``curl_options`` over the session's own, which are back when it returns."""
    session_options = session.curl_options
    # A redirect is followed inside curl, so its scheme is held to http and https there.
    session.curl_options = {**session_options, CurlOpt.REDIR_PROTOCOLS_STR: "http,https", **curl_options}
    try:
        return await session.request(url=url, method=cast("Any", method.upper()), **request_params)
    finally:
        session.curl_options = session_options


async def _perform_pinned(
    session: Any, url: str, method: str, validated_ip: str, proxy_pins: list[str], request_params: dict[str, Any]
) -> dict[str, Any]:
    """Hold curl to the validated addresses, then stream the size-capped body.

    Every connection to the destination goes to ``validated_ip``, whatever the host's name resolves
    to by then: curl connects to it, and a proxy is asked for a tunnel to it, while TLS and the
    ``Host`` header keep the name. ``proxy_pins`` hold each caller-supplied proxy to its own
    validated address. The body is size-capped chunk by chunk, and crossing the limit ends the
    transfer. Full-body ``elapsed``/``download_size``/``response_size`` are measured here and
    override curl's time-to-first-byte metrics.
    """
    curl_options = {CurlOpt.CONNECT_TO: _connect_to(session, validated_ip), CurlOpt.RESOLVE: proxy_pins}
    start = time.perf_counter()
    resp = await _send(session, url, method, curl_options, {**request_params, "stream": True})
    try:
        buffer = bytearray()
        async for chunk in resp.aiter_content():
            buffer.extend(chunk)
            url_guard.enforce_size(len(buffer))
    finally:
        # The response's own close waits for the whole body; a transfer that has ended takes no cancel.
        transfer = cast("asyncio.Task[None]", resp.astream_task)
        transfer.cancel()
        await asyncio.wait([transfer])
    elapsed = time.perf_counter() - start
    download_size = len(buffer)
    response_size = (getattr(resp, "header_size", None) or 0) + download_size
    return _serialize_response(
        resp,
        body=bytes(buffer),
        elapsed=elapsed,
        download_size=download_size,
        response_size=response_size,
    )


async def perform_request(
    url: str,
    method: str = "GET",
    session_key: str | None = None,
    clear_session_cookies: bool = True,
    session_params: dict[str, Any] | None = None,
    request_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute an HTTP request through a curl-backed session and return the response data.

    Includes status, body, headers, cookies, timing, and transfer metrics. An address that is not
    http or https raises ``ValueError``.
    """
    session_params = dict(session_params or {})
    request_params = dict(request_params or {})

    url = urljoin(session_params.get("base_url") or "", url)
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"only http and https addresses can be requested; got scheme {parsed.scheme!r}")

    guard_on = url_guard.guard_enabled()
    if guard_on:
        host = parsed.hostname
        if not host:
            raise url_guard.UrlGuardError(f"SSRF guard: URL has no host to check: {url!r}")
        # Resolve and validate once; every connection below goes to this exact address.
        validated_ip = await url_guard.resolve_and_validate(_lookup_name(host))
        request_params["allow_redirects"] = False
        proxy_pins = [*await _validate_proxies(session_params), *await _validate_proxies(request_params)]

    if session_key is not None:
        session_ctx = tai42_app.clients.client_ctx(CurlClient, session_params=session_params, share_key=session_key)
        session_turn = _session_guard(session_key)
    else:
        session_ctx = tai42_app.clients.client_ctx(CurlClient, session_params=session_params, fresh=True)
        session_turn = nullcontext()

    async with session_ctx as session, session_turn:
        if clear_session_cookies:
            session.cookies.clear()
            session.cookies.update(session_params.get("cookies"))
        if guard_on:
            return await _perform_pinned(session, url, method, validated_ip, proxy_pins, request_params)
        return _serialize_response(await _send(session, url, method, {}, request_params))
