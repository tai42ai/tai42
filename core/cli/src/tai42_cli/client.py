"""Shared HTTP client for the ``tai`` CLI's remote commands.

Every remote command talks to the server's ``/api/*`` surface — the SAME
routes the Studio calls — through this one client, so the envelope contract and
authentication live in exactly one place.

The wire contract:

* the api key travels in the ``x-api-key`` header;
* a success body is ``{"data": ...}`` and is unwrapped to the inner value;
* a failure body is ``{"error": "<message>"}`` and, together with the HTTP
  status, is raised as a typed :class:`ApiError` (401/404/409/400 each get their
  own subclass so callers can distinguish them);
* streaming runs are consumed frame by frame off an SSE response — never
  buffered whole.
"""

import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import IO, Any

import httpx
from tai42_contract.access_control import API_KEY_HEADER

# The read window must outlast the slowest documented fleet operation the CLI
# fronts (a config write blocks on the full worker-reload broadcast, whose fanout
# scales with worker count), so it is generous by default and the one dimension
# the override lever tunes. Connect stays snappy so a dead server still fails fast.
CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_READ_TIMEOUT_SECONDS = 120.0
WRITE_TIMEOUT_SECONDS = 30.0
POOL_TIMEOUT_SECONDS = 30.0


class ApiError(Exception):
    """A non-2xx response from the server API.

    ``message`` is the server's ``{"error": ...}`` text where present, with the failed
    members and the outcome sent beside it, else the raw response body. ``status_code``
    is the HTTP status.
    """

    def __init__(self, message: str, *, status_code: int) -> None:
        """Store the server ``message`` and HTTP ``status_code`` on the error."""
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class AuthError(ApiError):
    """A 401 — the request carried no API key the server would accept."""


class NotFoundError(ApiError):
    """A 404 — the addressed resource does not exist."""


class ConflictError(ApiError):
    """A 409 — the request conflicts with the current server state."""


class BadRequestError(ApiError):
    """A 400 — the server rejected the request payload."""


_STATUS_ERRORS: dict[int, type[ApiError]] = {
    400: BadRequestError,
    401: AuthError,
    404: NotFoundError,
    409: ConflictError,
}


def _server_message(response: httpx.Response) -> str | None:
    """The server's error message from a response body.

    A failed run's ``outcome`` follows the text as JSON, whole and unread.
    Returns ``None`` when the body is not the JSON ``{"error": ...}`` envelope.
    """
    try:
        body = response.json()
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(body, Mapping):
        error = body.get("error")
        if isinstance(error, str):
            fields = body.get("fields")
            if isinstance(fields, list) and fields:
                error = f"{error}: {'; '.join(_failed_member(entry) for entry in fields)}"
            if "outcome" in body:
                error = f"{error}: {json.dumps(body['outcome'], ensure_ascii=False)}"
            return error
    return None


def _failed_member(entry: Mapping[str, Any]) -> str:
    """One ``fields`` entry as ``<loc joined by '.'> (<type>)``."""
    return f"{'.'.join(str(part) for part in entry['loc'])} ({entry['type']})"


def _error_from_response(response: httpx.Response) -> ApiError:
    status = response.status_code
    message = _server_message(response) or response.text.strip()
    if status == 401:
        detail = message or "no valid API key was accepted by the server"
        return AuthError(f"not authenticated: {detail}", status_code=401)
    if not message:
        message = f"HTTP {status}"
    error_cls = _STATUS_ERRORS.get(status, ApiError)
    return error_cls(message, status_code=status)


def _unwrap(response: httpx.Response) -> Any:
    """Return the ``data`` payload of a success response.

    Raises on any status but a success, a redirect included, and on a malformed success envelope.
    """
    if not response.is_success:
        raise _error_from_response(response)
    if response.status_code == 204 or not response.content:
        return None
    try:
        body = response.json()
    except (json.JSONDecodeError, ValueError) as exc:
        # A 2xx whose body is not JSON (a proxy's HTML page, say) is as malformed as
        # a missing ``data`` key — surface it as the same typed error, not a raw decode.
        raise ApiError(
            f"malformed success envelope (body is not JSON): {response.text!r}",
            status_code=response.status_code,
        ) from exc
    if not isinstance(body, Mapping) or "data" not in body:
        raise ApiError(
            f"malformed success envelope (expected a 'data' key): {body!r}",
            status_code=response.status_code,
        )
    return body["data"]


def _iter_sse_lines(texts: Iterable[str]) -> Iterator[str]:
    """The lines of an SSE body, cut at CRLF, LF and CR alone: any other separator is part of a value.

    A line the stream ends inside completes no frame and is left out.
    """
    parts: list[str] = []
    after_cr = False
    for text in texts:
        # A CR ends its line at once; an LF opening the next text belongs to that same line end.
        unread = text.removeprefix("\n") if after_cr else text
        after_cr = text.endswith("\r")
        *ended, rest = unread.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if ended:
            yield "".join([*parts, ended[0]])
            yield from ended[1:]
            parts = []
        parts.append(rest)


def iter_sse_data(lines: Iterator[str]) -> Iterator[tuple[str | None, str, str | None]]:
    """Yield ``(event, data, id)`` for each SSE frame from a line iterator.

    The server emits one JSON object per frame as a single ``data:`` line
    terminated by a blank line. ``event`` and ``id`` are the values of that
    frame's own ``event:`` and ``id:`` lines, each ``None`` where the frame has none.
    Comment/keepalive lines (a leading ``:``) and any other SSE fields are
    ignored; multi-line ``data:`` values are joined with newlines. A frame the
    stream ends inside, before its blank line, is incomplete and is not yielded.
    """
    event: str | None = None
    frame_id: str | None = None
    data_parts: list[str] = []
    for line in lines:
        if line == "":
            if data_parts:
                yield event, "\n".join(data_parts), frame_id
            event = None
            frame_id = None
            data_parts = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "data":
            data_parts.append(value)
        elif field == "event":
            event = value
        elif field == "id":
            frame_id = value


class ApiClient:
    """A thin httpx wrapper that owns the api-key header and the envelope.

    Construct with a ``base_url`` and an ``api_key``; inject ``transport`` in tests
    to serve responses from a fake without any network. ``api_key=None`` builds an
    ANONYMOUS client that sends no credential header — the one public door the CLI
    calls (``tai auth claim`` exchanging a claim token, which the caller has no key for
    yet); every other command passes a real key.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        transport: httpx.BaseTransport | None = None,
        read_timeout: float = DEFAULT_READ_TIMEOUT_SECONDS,
    ) -> None:
        """Build a client for ``base_url`` authenticating with ``api_key`` (``None`` = anonymous).

        Inject ``transport`` to serve responses from a fake in tests; ``read_timeout``
        tunes the read window for slow fleet operations.
        """
        # No key → no api-key header at all, so a public route is never handed a
        # stale/wrong credential (which its always-public middleware would ignore, but a
        # protected route would 401 on).
        headers = {API_KEY_HEADER: api_key} if api_key is not None else {}
        timeout = httpx.Timeout(
            connect=CONNECT_TIMEOUT_SECONDS,
            read=read_timeout,
            write=WRITE_TIMEOUT_SECONDS,
            pool=POOL_TIMEOUT_SECONDS,
        )
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers=headers,
        )

    def __enter__(self) -> "ApiClient":
        """Enter the context manager, returning this client."""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Close the client on context-manager exit."""
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._client.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        """Send an auth'd request and return the unwrapped ``data`` payload."""
        response = self._client.request(method, path, json=json, params=params)
        return _unwrap(response)

    def request_raw(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
        content: bytes | Iterable[bytes] | None = None,
        headers: Mapping[str, str] | None = None,
        files: Sequence[tuple[str, tuple[str, bytes | IO[bytes]]]] | None = None,
        fields: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Perform the auth'd request and return the RAW response, no envelope unwrapped.

        Still raises the typed error on any status but a success. The download routes (a
        bare backup document, a CSV/JSON export) answer outside the ``{"data": ...}``
        envelope, so their callers read the body directly while keeping this
        module's auth, base URL, and typed errors. ``content`` is the raw body: bytes, or an
        iterable of byte chunks (an open binary file included) sent as it is read and never
        held whole. ``files`` sends a multipart form, one part per ``(field, (filename, content))``, a
        field repeated for more files and an open file read as it is sent; ``fields`` are the
        form's ordinary parts, before its files.
        """
        response = self._client.request(
            method, path, json=json, params=params, content=content, headers=headers, files=files, data=fields
        )
        if not response.is_success:
            raise _error_from_response(response)
        return response

    def get(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        """Send an auth'd GET and return the unwrapped ``data`` payload."""
        return self.request("GET", path, params=params)

    def post(
        self,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        """Send an auth'd POST and return the unwrapped ``data`` payload."""
        return self.request("POST", path, json=json, params=params)

    def patch(
        self,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        """Send an auth'd PATCH and return the unwrapped ``data`` payload."""
        return self.request("PATCH", path, json=json, params=params)

    def put(
        self,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        """Send an auth'd PUT and return the unwrapped ``data`` payload."""
        return self.request("PUT", path, json=json, params=params)

    def delete(
        self,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        """Send an auth'd DELETE and return the unwrapped ``data`` payload."""
        return self.request("DELETE", path, json=json, params=params)

    @contextmanager
    def open_raw(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Iterator[httpx.Response]:
        """Open the auth'd request's RAW response with its body still unread.

        Entering opens the connection and checks the status: a connection that
        cannot be made raises on entry, any status but a success raises the typed error
        on entry, so the caller tells a response never opened from one that opened
        and then dropped while its body is read. The caller reads the body in
        chunks (``iter_bytes``) inside the ``with``; leaving it closes the response.
        """
        with self._client.stream(method, path, json=json, params=params, headers=headers) as response:
            if not response.is_success:
                response.read()
                raise _error_from_response(response)
            yield response

    @contextmanager
    def open_stream(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Iterator[Iterator[tuple[str | None, str, str | None]]]:
        """Open an SSE response as :meth:`open_raw` does, then give its frames as ``(event, data, id)``.

        The frames are read one by one as they arrive, each as :func:`iter_sse_data`
        yields it. ``headers`` are sent beside the stream's ``accept``.
        """
        accept = {**(headers or {}), "accept": "text/event-stream"}
        with self.open_raw(method, path, json=json, params=params, headers=accept) as response:
            yield iter_sse_data(_iter_sse_lines(response.iter_text()))

    def stream(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Iterator[tuple[str | None, str, str | None]]:
        """Yield each SSE frame of :meth:`open_stream` as ``(event, data, id)``, incrementally."""
        with self.open_stream(method, path, json=json, params=params, headers=headers) as frames:
            yield from frames
