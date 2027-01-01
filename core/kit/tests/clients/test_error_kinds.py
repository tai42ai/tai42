"""The error kinds of the HTTP, stream, curl and model-client errors, and the MCP code's stamp."""

from __future__ import annotations

from importlib import import_module
from typing import Any

import aiohttp
import anyio
import httpx
import httpx2
import pytest
from curl_cffi.requests import exceptions as curl_errors
from langchain_core.exceptions import ModelConnectionError, ModelRateLimitError, ModelTimeoutError
from mcp.shared.exceptions import McpError
from mcp.types import INVALID_PARAMS, METHOD_NOT_FOUND, URL_ELICITATION_REQUIRED, ErrorData
from tai42_contract.errors import ERROR_KIND_ATTR, ErrorKind, error_kind, is_transport_error

from tai42_kit.clients.impl.mcp import FastMCPClient

# Importing each registers the error kinds of its clients.
import_module("tai42_kit.clients.impl.curl")
import_module("tai42_kit.llm.models")

_REQUEST = httpx.Request("GET", "http://upstream.invalid/")


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (httpx.ConnectTimeout("slow", request=_REQUEST), ErrorKind.TIMED_OUT),
        (httpx.ReadTimeout("slow", request=_REQUEST), ErrorKind.TIMED_OUT),
        (httpx.ConnectError("refused", request=_REQUEST), ErrorKind.UNAVAILABLE),
        (httpx.RemoteProtocolError("torn", request=_REQUEST), ErrorKind.UNAVAILABLE),
        (anyio.ClosedResourceError(), ErrorKind.UNAVAILABLE),
        (anyio.BrokenResourceError(), ErrorKind.UNAVAILABLE),
    ],
)
def test_transport_classes_resolve_their_kind_and_are_transport_errors(exc: BaseException, kind: ErrorKind):
    assert error_kind(exc) is kind
    assert is_transport_error(exc) is True


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (curl_errors.Timeout("slow"), ErrorKind.TIMED_OUT),
        (curl_errors.ReadTimeout("slow"), ErrorKind.TIMED_OUT),
        (curl_errors.ConnectionError("refused"), ErrorKind.UNAVAILABLE),
        (curl_errors.DNSError("no such host"), ErrorKind.UNAVAILABLE),
        (curl_errors.ProxyError("no proxy"), ErrorKind.UNAVAILABLE),
        (curl_errors.HTTPError("503"), ErrorKind.UNKNOWN),
        (httpx2.ReadTimeout("slow"), ErrorKind.TIMED_OUT),
        (httpx2.ConnectError("refused"), ErrorKind.UNAVAILABLE),
        (httpx2.RemoteProtocolError("torn"), ErrorKind.UNAVAILABLE),
        (httpx2.InvalidURL("no address"), ErrorKind.UNKNOWN),
        (aiohttp.ServerTimeoutError("slow"), ErrorKind.TIMED_OUT),
        (aiohttp.ClientOSError("refused"), ErrorKind.UNAVAILABLE),
        (aiohttp.ServerDisconnectedError(), ErrorKind.UNAVAILABLE),
        (aiohttp.ClientPayloadError("torn"), ErrorKind.UNAVAILABLE),
        (aiohttp.ClientError("other"), ErrorKind.UNKNOWN),
        (ModelConnectionError("refused"), ErrorKind.UNAVAILABLE),
        (ModelTimeoutError("slow"), ErrorKind.TIMED_OUT),
        (ModelRateLimitError("429"), ErrorKind.UNKNOWN),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else str(value),
)
def test_a_service_s_client_error_has_its_kind_and_is_no_platform_transport_failure(
    exc: BaseException, kind: ErrorKind
):
    assert error_kind(exc) is kind
    assert is_transport_error(exc) is False


class _StubSession:
    """Stands in for the fastmcp ``Client`` the pool leases."""


def _stub_mcp_client_cls() -> type[FastMCPClient]:
    """A FastMCP pooled client over a stub session (fresh class per test: the pool is keyed by class)."""

    class _StubFastMCPClient(FastMCPClient):
        async def _create(self, **kwargs) -> Any:
            return _StubSession()

        async def _close(self, client):
            return None

    return _StubFastMCPClient


async def _raise_inside_lease(exc: BaseException) -> BaseException:
    with pytest.raises(type(exc)) as caught:
        async with _stub_mcp_client_cls()().current(config={"url": "http://upstream.invalid/mcp"}):
            raise exc
    return caught.value


@pytest.mark.parametrize(
    ("code", "kind", "transport"),
    [
        (408, ErrorKind.TIMED_OUT, True),
        (INVALID_PARAMS, ErrorKind.BAD_INPUT, False),
        (METHOD_NOT_FOUND, ErrorKind.NOT_FOUND, False),
        (URL_ELICITATION_REQUIRED, ErrorKind.UNAUTHORIZED, False),
        (-32603, ErrorKind.UPSTREAM_ERROR, False),
    ],
)
async def test_an_mcp_error_inside_the_lease_is_stamped_with_its_codes_kind(
    code: int, kind: ErrorKind, transport: bool
) -> None:
    raised = await _raise_inside_lease(McpError(ErrorData(code=code, message="m")))
    assert error_kind(raised) is kind
    assert is_transport_error(raised) is transport


async def test_a_wrapper_raised_from_a_stamped_408_resolves_timed_out_and_is_not_transport():
    raised = await _raise_inside_lease(McpError(ErrorData(code=408, message="read timeout")))

    class _DispatchError(Exception):
        """Shaped like a dispatch seam's own error raised ``from`` the MCP error."""

    wrapper = _DispatchError("dispatch failed")
    wrapper.__cause__ = raised
    assert error_kind(wrapper) is ErrorKind.TIMED_OUT
    assert is_transport_error(wrapper) is False


async def test_an_already_stamped_mcp_error_keeps_its_stamp():
    err = McpError(ErrorData(code=INVALID_PARAMS, message="m"))
    setattr(err, ERROR_KIND_ATTR, ErrorKind.CONFLICT)
    raised = await _raise_inside_lease(err)
    assert error_kind(raised) is ErrorKind.CONFLICT


async def test_a_non_mcp_error_inside_the_lease_is_left_unstamped():
    raised = await _raise_inside_lease(KeyError("caller bug"))
    assert error_kind(raised) is ErrorKind.UNKNOWN
    assert is_transport_error(raised) is False
