"""The refusing proxy: every request through it, a tunnel or a plain one, is answered ``403`` and goes nowhere."""

from __future__ import annotations

import http.client
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

from tai42_e2e.recording_proxy import TargetServer
from tai42_e2e.refusing_proxy import REFUSAL, RefusingProxy
from tai42_e2e.started_servers import started

pytestmark = pytest.mark.needs("no-stack")


@pytest.fixture
def proxy() -> Iterator[RefusingProxy]:
    yield from started(RefusingProxy())


@pytest.fixture
def target() -> Iterator[TargetServer]:
    yield from started(TargetServer())


def _exchange(proxy: RefusingProxy, request: bytes) -> bytes:
    with socket.create_connection((proxy.host, proxy.port), timeout=10.0) as connection:
        connection.sendall(request)
        answer = b""
        while chunk := connection.recv(4096):
            answer += chunk
    return answer


def test_a_tunnel_is_refused_and_the_connection_closed(proxy: RefusingProxy) -> None:
    answer = _exchange(proxy, b"CONNECT api.example.com:443 HTTP/1.1\r\nHost: api.example.com:443\r\n\r\n")
    assert answer == REFUSAL


def test_a_plain_request_is_refused_and_never_reaches_its_host(proxy: RefusingProxy, target: TargetServer) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy.url}))
    with pytest.raises(urllib.error.HTTPError) as refused:
        opener.open(f"{target.url}/ok", timeout=10.0)
    refused.value.close()
    assert refused.value.code == 403
    assert target.records == []


def test_a_tls_request_through_it_fails_at_the_tunnel(proxy: RefusingProxy) -> None:
    connection = http.client.HTTPSConnection(proxy.host, proxy.port, timeout=10.0)
    connection.set_tunnel("api.example.com", 443)
    with pytest.raises(OSError, match="403"):
        connection.request("GET", "/")
    connection.close()
