"""The platform's lookups answer the names given them, and every other name as the host's resolver does.

Each lookup goes through a running event loop's ``getaddrinfo``, on asyncio's loop and on uvloop's.
"""

from __future__ import annotations

import asyncio
import asyncio.base_events
import contextlib
import socket
import subprocess
import sys
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
import uvloop

from tai42_e2e_fixtures.platform_resolving import platform_resolving

pytestmark = pytest.mark.needs("no-stack")

_ANSWERED = "answered.platform-resolving.e2e.test"
_UNANSWERED = "unanswered.platform-resolving.e2e.test"

type _Runner = Callable[[Coroutine[Any, Any, Any]], Any]

_RUNNERS = pytest.mark.parametrize("run", [asyncio.run, uvloop.run], ids=["asyncio", "uvloop"])


async def _addresses(host: str) -> set[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return {str(info[4][0]) for info in infos}


@_RUNNERS
def test_within_the_block_a_given_name_answers_its_address(run: _Runner) -> None:
    with platform_resolving({_ANSWERED: "203.0.113.7"}):
        assert run(_addresses(_ANSWERED)) == {"203.0.113.7"}


@_RUNNERS
def test_within_the_block_another_name_resolves_as_the_host_resolves_it(run: _Runner) -> None:
    with platform_resolving({_ANSWERED: "203.0.113.7"}):
        assert "127.0.0.1" in run(_addresses("localhost"))
        with pytest.raises(socket.gaierror):
            run(_addresses(_UNANSWERED))


class _BlockFailedError(Exception):
    pass


def _return() -> None:
    pass


def _raise() -> None:
    raise _BlockFailedError


def _cancel() -> None:
    raise asyncio.CancelledError


@_RUNNERS
@pytest.mark.parametrize("block", [_return, _raise, _cancel], ids=["returns", "raises", "cancelled"])
def test_after_the_block_both_loops_lookups_are_restored_and_the_name_no_longer_answers(
    run: _Runner, block: Callable[[], None]
) -> None:
    before = asyncio.base_events.BaseEventLoop.__dict__["getaddrinfo"]
    with contextlib.suppress(_BlockFailedError, asyncio.CancelledError), platform_resolving({_ANSWERED: "203.0.113.7"}):
        block()
    assert asyncio.base_events.BaseEventLoop.__dict__["getaddrinfo"] is before
    assert "getaddrinfo" not in uvloop.Loop.__dict__
    with pytest.raises(socket.gaierror):
        run(_addresses(_ANSWERED))


_PROCESS_CHECK = f"""
import asyncio, asyncio.base_events, importlib, socket, sys, uvloop
module = importlib.import_module(sys.argv[1])
wrapped = (asyncio.base_events.BaseEventLoop.getaddrinfo, uvloop.Loop.getaddrinfo)
importlib.reload(module)
assert (asyncio.base_events.BaseEventLoop.getaddrinfo, uvloop.Loop.getaddrinfo) == wrapped, "wrapped again"

async def addresses(host):
    return {{i[4][0] for i in await asyncio.get_running_loop().getaddrinfo(host, 443)}}

async def check():
    for name, address in getattr(module, sys.argv[2]).items():
        assert await addresses(name) == {{address}}, name
    assert "127.0.0.1" in await addresses("localhost")
    try:
        await addresses({_UNANSWERED!r})
    except socket.gaierror:
        return "ok"
    return "answered"

print(uvloop.run(check()), asyncio.run(check()))
"""


@pytest.mark.parametrize(
    ("module", "answers"),
    [
        ("signin_way_hosts_resolving", "SIGNIN_WAY_HOST_ADDRESSES"),
        ("claude_code_hosts_resolving", "CLAUDE_CODE_HOST_ADDRESSES"),
    ],
)
def test_a_lifecycle_module_answers_its_hosts_for_the_process_once_however_often_it_runs(
    module: str, answers: str
) -> None:
    done = subprocess.run(
        [sys.executable, "-c", _PROCESS_CHECK, f"tai42_e2e_fixtures.{module}", answers],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok ok"
