"""The worker holding a set's sessions: which process it is, its loss, its log, its graceful stop and its respawn,
and a send its end leaves unanswered."""

from __future__ import annotations

import asyncio
from typing import Any

from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for, wait_for_async

#: How long a take-over is waited for: the respawn, the lease's lapse and a walk.
TAKE_OVER_DEADLINE = 90.0

#: How long a worker's graceful stop runs before it is killed: the server's own cap on the requests it still serves,
#: then the app's stop, the holders' bound among it.
STOP_GRACE = 60.0

#: The line the server writes as the app's stop begins; the app tells each of its holders at once after it.
APP_STOP_LINE = "Waiting for application shutdown."


def holding_process(stack: TaiStack) -> str:
    """The process serving ``stack.port_a``, the port ``person`` sends through: a sender takes the hold of a session
    none holds, so it holds every session the sets open there."""
    serving = [name for name in stack.specs if stack.port_a in stack.ports_for(name)]
    if len(serving) != 1:
        raise RuntimeError(f"the {stack.config.name!r} stack has no one process serving port {stack.port_a}: {serving}")
    return serving[0]


def lose_the_holder(stack: TaiStack) -> None:
    """Kill the worker holding the session outright, then respawn it."""
    holder = holding_process(stack)
    stack.kill(holder)
    stack.restart(holder)


def worker_log_size(stack: TaiStack) -> int:
    """The size of the holding worker's log now: where what it writes from here begins."""
    path = stack.process(holding_process(stack)).log_path
    return path.stat().st_size if path.exists() else 0


def worker_log_since(stack: TaiStack, offset: int) -> str:
    """What the holding worker wrote to its log from ``offset`` on."""
    with stack.process(holding_process(stack)).log_path.open("rb") as log:
        log.seek(offset)
        return log.read().decode("utf-8", errors="replace")


def begin_the_worker_s_stop(stack: TaiStack) -> asyncio.Future[None]:
    """Stop the worker holding the session as its process manager does, a SIGTERM; the stop, done once it exited."""
    handle = stack.process(holding_process(stack))
    return asyncio.ensure_future(asyncio.to_thread(handle.terminate, sigterm_grace=STOP_GRACE))


async def wait_for_the_app_s_stop(stack: TaiStack, offset: int) -> None:
    """Return once the holding worker's app began its stop: ``APP_STOP_LINE`` in its log from ``offset`` on."""

    async def stopping() -> bool:
        return APP_STOP_LINE in worker_log_since(stack, offset)

    await wait_for_async(stopping, deadline=STOP_GRACE, message="the worker's app never began its stop")


def respawn_the_worker(stack: TaiStack) -> None:
    """Start the holding worker again once it ended."""
    stack.restart(holding_process(stack))


def respawn_after_the_engine_ended_it(stack: TaiStack) -> None:
    """Wait for the holding worker the fake kind ended, then respawn it."""
    holder = holding_process(stack)
    handle = stack.procs[holder]
    wait_for(lambda: not handle.is_running() or None, deadline=60.0, message="the fake kind never ended its worker")
    stack.restart(holder)


async def send_abandoned(sending: asyncio.Future[Any]) -> None:
    """Let go of a send its worker's end leaves unanswered."""
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


__all__ = [
    "APP_STOP_LINE",
    "STOP_GRACE",
    "TAKE_OVER_DEADLINE",
    "begin_the_worker_s_stop",
    "holding_process",
    "lose_the_holder",
    "respawn_after_the_engine_ended_it",
    "respawn_the_worker",
    "send_abandoned",
    "wait_for_the_app_s_stop",
    "worker_log_since",
    "worker_log_size",
]
