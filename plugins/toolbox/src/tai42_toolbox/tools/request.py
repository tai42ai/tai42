"""The ``request`` tool: an HTTP request backed by tai42-kit's pooled curl client.

Requests without a ``session_key`` use a one-shot session; a ``session_key`` reuses a pooled session
(shared cookies and connections) across calls with equal ``session_params``.
Execution, serialization, and SSRF pinning live in :mod:`tai42_toolbox._internal.tools.http_client`.
A call needs the ``http`` extra and fails with an install hint when it is absent. The tool loads
without it, so a server whose install brought no extras still starts.
"""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app


@tai42_app.tools.tool(tags={"http"})
async def request(
    url: str,
    method: str = "GET",
    session_key: str | None = None,
    clear_session_cookies: bool = True,
    session_params: dict[str, Any] | None = None,
    request_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute an HTTP request through a curl-backed session.

    Args:
        url: The target URL, ``http`` or ``https``.
        method: HTTP method (e.g. ``"GET"``, ``"POST"``). Defaults to ``"GET"``.
        session_key: Reuse key. Requests sharing a key and equal
            ``session_params`` share cookies and connections; with different
            ``session_params`` they share neither. Omit it for a one-shot
            session.
        clear_session_cookies: Clear the cookies earlier requests left before
            this one; cookies given in ``session_params`` are kept. Defaults
            to ``True``.
        session_params: ``AsyncSession`` configuration (e.g.
            ``{"impersonate": "chrome110", "proxies": {...}}``).
        request_params: ``session.request`` configuration (e.g.
            ``{"headers": {...}, "json": {...}}``).

    Returns:
        The response data (status, body, headers, cookies, timing, and the
        request's transfer metrics — measured across the full body read when the
        guard is on, otherwise curl's own values).
    """
    from tai42_toolbox._internal.tools.http_client import perform_request

    return await perform_request(
        url,
        method=method,
        session_key=session_key,
        clear_session_cookies=clear_session_cookies,
        session_params=session_params,
        request_params=request_params,
    )
