"""``request_once`` against a loopback server: a redirect is answered and not followed, and what is sent arrives."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app

from tai42_kit.clients import request_once
from tai42_kit.clients.testing import PooledClients
from tai42_kit.net.testing import RoutedReplyServer, routed_reply_server


class _ClientsApp:
    clients = PooledClients()


@pytest.fixture(autouse=True)
def _real_pool() -> Iterator[None]:
    with tai42_app.bound(_ClientsApp()):
        yield


@pytest.fixture
def server() -> Iterator[RoutedReplyServer]:
    with routed_reply_server(lambda _request: (200, {}, "ok")) as started:
        yield started


async def test_a_redirect_is_answered_and_not_followed(server: RoutedReplyServer):
    server.set_responder(lambda _request: (302, {"Location": f"{server.base_url}/elsewhere"}, ""))
    status, headers, _text = await request_once(
        "GET", f"{server.base_url}/start", headers={"Authorization": "Bearer x"}, timeout=10
    )
    assert (status, headers["location"]) == (302, f"{server.base_url}/elsewhere")
    assert [request["path"] for request in server.requests] == ["/start"]


async def test_an_error_status_is_returned_with_its_body_and_lowercased_headers(server: RoutedReplyServer):
    server.set_responder(lambda _request: (503, {"Retry-After": "7"}, "busy"))
    status, headers, text = await request_once("GET", server.base_url, headers={}, timeout=10)
    assert (status, headers["retry-after"], text) == (503, "7", "busy")
    assert all(name == name.lower() for name in headers)


async def test_the_method_headers_params_and_data_reach_the_server(server: RoutedReplyServer):
    await request_once(
        "POST", f"{server.base_url}/things", headers={"X-Key": "k"}, data="a=1", params={"name": "x&y"}, timeout=10
    )
    (request,) = server.requests
    assert (request["method"], request["path"], request["body"]) == ("POST", "/things", "a=1")
    assert request["query"] == {"name": ["x&y"]}
    assert request["headers"]["x-key"] == "k"


def test_the_clients_package_imports_without_the_curl_driver():
    code = "import sys; sys.modules['curl_cffi'] = None; import tai42_kit.clients"
    subprocess.run([sys.executable, "-c", code], check=True)
