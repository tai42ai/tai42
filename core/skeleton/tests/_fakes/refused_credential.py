"""What a lease of the pooled MCP client raises for a call its server refused with a 401 before running it."""

from __future__ import annotations

import httpx
from tai42_contract.errors import ClientRequestNotRunError


def unauthorized() -> httpx.HTTPStatusError:
    """The HTTP error of a request answered 401."""
    request = httpx.Request("POST", "http://srv.test/mcp")
    return httpx.HTTPStatusError("Client error '401'", request=request, response=httpx.Response(401, request=request))


def refused_call() -> ClientRequestNotRunError:
    """The lease's failure, chaining the 401."""
    refused = ClientRequestNotRunError("the credential was refused")
    refused.__cause__ = unauthorized()
    return refused
