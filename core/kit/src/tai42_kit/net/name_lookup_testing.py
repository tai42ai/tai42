"""Name lookups that answer from a table of names, for tests.

An answer is what :func:`socket.getaddrinfo` returns for a TCP lookup: one entry per address, of the
address's own family, in the order given.
"""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterable, Mapping, Sequence
from ipaddress import ip_address
from typing import Any

__all__ = ["lookup_answer", "lookup_answering"]


def lookup_answer(addresses: Iterable[str]) -> list[tuple[Any, ...]]:
    """The entries a TCP lookup answering ``addresses`` returns, in their order."""
    return [_entry(address) for address in addresses]


def _entry(address: str) -> tuple[Any, ...]:
    if ip_address(address).version == 6:
        return (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 0, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 0))


def lookup_answering(answers: Mapping[str, Sequence[str]]) -> Callable[..., list[tuple[Any, ...]]]:
    """A :func:`socket.getaddrinfo` answering a name of ``answers`` with its addresses, an address as itself.

    ``answers`` is read at each lookup, so a change to it changes what later lookups answer. Any other
    name fails as a name the host's lookup does not know.
    """

    def getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        if host in answers:
            return lookup_answer(answers[host])
        try:
            address = ip_address(host)
        except ValueError:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
        return lookup_answer([str(address)])

    return getaddrinfo
