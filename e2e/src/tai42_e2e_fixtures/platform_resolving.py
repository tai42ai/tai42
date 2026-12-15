"""The platform's name lookups answering chosen names with chosen addresses, every other name as the host does.

The platform resolves a name through the running event loop's ``getaddrinfo``, on asyncio's loop or on
uvloop's, whose lookup never reaches ``socket.getaddrinfo``; the answer is installed on both loop classes. A
name answered here gets one IPv4 TCP answer, its address, and any other name goes to the lookup that stood
before.
"""

from __future__ import annotations

import asyncio.base_events
import contextlib
import functools
import socket
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import Any
from unittest import mock

import uvloop

type _Lookup = Callable[..., Awaitable[Any]]

_LOOP_CLASSES: tuple[type, ...] = (asyncio.base_events.BaseEventLoop, uvloop.Loop)


def _answering(answers: Mapping[str, str], before: _Lookup) -> _Lookup:
    """A loop's lookup answering each name of ``answers`` with its address, every other name through ``before``."""

    async def getaddrinfo(self: Any, host: Any, *args: Any, **kwargs: Any) -> Any:
        address = answers.get(host) if isinstance(host, str) else None
        if address is None:
            return await before(self, host, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 0))]

    return getaddrinfo


def _lookups(answers: Mapping[str, str]) -> Iterator[tuple[type, _Lookup]]:
    """Each loop class with a lookup answering ``answers`` over the lookup the class has now."""
    for loop_class in _LOOP_CLASSES:
        yield loop_class, _answering(answers, loop_class.getaddrinfo)


@contextlib.contextmanager
def platform_resolving(answers: Mapping[str, str]) -> Iterator[None]:
    """Run the block with the platform's lookups answering ``answers``, every other name as before."""
    with contextlib.ExitStack() as stack:
        for loop_class, lookup in _lookups(answers):
            stack.enter_context(mock.patch.object(loop_class, "getaddrinfo", lookup))
        yield


@functools.cache
def _process_answers() -> dict[str, str]:
    """The map the process's lookups answer from, installed over the process's lookups once."""
    answers: dict[str, str] = {}
    for loop_class, lookup in _lookups(answers):
        setattr(loop_class, "getaddrinfo", lookup)  # noqa: B010
    return answers


def answer_for_the_process(answers: Mapping[str, str]) -> None:
    """Have the process's lookups answer ``answers`` from now on, replacing what an earlier call set.

    A module that calls it at import may run again in the same process; the lookups stay wrapped once.
    """
    process_answers = _process_answers()
    process_answers.clear()
    process_answers.update(answers)
