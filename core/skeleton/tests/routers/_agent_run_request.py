"""The request a caller sends to an agent's run door."""

from __future__ import annotations

from starlette.requests import Request

from .._http_requests import http_request


def agent_run_request(name: str, body: bytes, *, disconnect: bool = False) -> Request:
    """A JSON ``POST`` to agent ``name``'s run door; after ``body`` the client disconnects when ``disconnect``,
    else stays connected."""
    return http_request(
        "POST",
        f"/api/agents/{name}/runs",
        body=body,
        headers={"content-type": "application/json"},
        path_params={"name": name},
        client=("1.2.3.4", 1),
        after_body="disconnect" if disconnect else "connected",
    )
