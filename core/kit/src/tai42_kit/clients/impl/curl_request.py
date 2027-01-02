"""One request through a curl session of its own, for a caller whose headers carry a credential."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from tai42_contract.app import tai42_app

from tai42_kit.clients.impl.curl import CurlClient


async def request_once(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    data: str | None = None,
    params: Mapping[str, str] | None = None,
    timeout: float,
) -> tuple[int, dict[str, str], str]:
    """Send one request through a fresh curl session and return ``(status, lowercased headers, body text)``.

    Redirects are OFF: libcurl replays custom headers across a redirect hop, so following a 3xx would
    hand a credential in ``headers`` to another host. Every status is returned, a 3xx and an error among
    them: the caller decides what it means. ``timeout`` is in seconds.
    """
    async with tai42_app.clients.client_ctx(CurlClient, session_params={}, fresh=True) as session:
        resp = await session.request(
            url=url,
            method=cast("Any", method),
            headers=headers,
            data=data,
            params=None if params is None else dict(params),
            timeout=timeout,
            allow_redirects=False,
        )
        resp_headers = {key.lower(): value for key, value in resp.headers.items() if value is not None}
        return resp.status_code, resp_headers, resp.text
