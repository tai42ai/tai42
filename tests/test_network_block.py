"""The test sessions block the network: a connect of Python's socket to an outside host raises."""

from __future__ import annotations

import socket

import pytest
from pytest_socket import SocketConnectBlockedError


# The error also warns with its own message as it is built.
@pytest.mark.filterwarnings("ignore:A test tried to use socket")
def test_a_connect_to_an_outside_address_is_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # Without the block the connect ends here instead of at TCP's own timeout.
        sock.settimeout(1)
        with pytest.raises(SocketConnectBlockedError):
            # A documentation address (RFC 5737), which no network routes.
            sock.connect(("192.0.2.1", 443))
