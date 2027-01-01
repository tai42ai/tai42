"""The worker holding a session: which process it is, its loss, its log, its graceful stop and its respawn, and a send
its end leaves unanswered."""

from __future__ import annotations

import asyncio
from typing import Any

from tai42_e2e.restarts import deployment_processes
from tai42_e2e.session_store import stored_holder
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.session_holder_names import SESSION_HOLDER_PATH
from tai42_e2e_waiting import wait_for, wait_for_async

#: How long a take-over is waited for: the respawn, the lease's lapse and a walk.
TAKE_OVER_DEADLINE = 90.0

#: How long the worker holding a session is looked for: a hold just taken is recorded before its holder runs.
HOLD_DEADLINE = 10.0

#: How long a worker's graceful stop runs before it is killed: the server's own cap on the requests it still serves,
#: then the app's stop, the holders' bound among it.
STOP_GRACE = 60.0

#: The line the server writes as the app's stop begins; the app tells each of its holders at once after it.
APP_STOP_LINE = "Waiting for application shutdown."


async def _hold(stack: TaiStack, session_id: str) -> tuple[str, str]:
    """The process whose worker holds the session, and its hold's token.

    Any worker may hold a session: its sender and every worker's walk try the hold alike. The record names the holder
    by its token, so the holding worker is the one that answers with that token. A backend process may hold one too and
    answers on no port, so a stack that runs one is refused.
    """
    processes = deployment_processes(stack)
    unasked = [name for name in processes if not stack.ports_for(name)]
    if unasked:
        raise RuntimeError(
            f"the {stack.config.name!r} stack runs {unasked}, which may hold session {session_id} and answer on no "
            "port; a session's holder is looked up on a stack with no backend process"
        )

    async def holding() -> tuple[str, str] | None:
        recorded = stored_holder(stack, session_id)
        if recorded is None:
            return None
        for name in processes:
            if not stack.process(name).is_running():
                continue
            [port] = stack.ports_for(name)
            answer = await stack.api(port).get(SESSION_HOLDER_PATH.format(session_id=session_id))
            if answer["token"] == recorded:
                return name, recorded
        return None

    return await wait_for_async(holding, deadline=HOLD_DEADLINE, message=f"no worker holds session {session_id}")


async def holding_process(stack: TaiStack, session_id: str) -> str:
    """The process whose worker holds the session, which a set has held: its turn runs, its work is open or its engine
    is kept up. A session no worker holds fails the wait."""
    process, _ = await _hold(stack, session_id)
    return process


def port_beside(stack: TaiStack, process: str) -> int:
    """The app port of the replica beside ``process``."""
    [port] = [port for port in stack.app_ports if port not in stack.ports_for(process)]
    return port


async def kill_the_holder(stack: TaiStack, session_id: str) -> str:
    """Kill the worker holding the session outright and leave it down; its process.

    Raises where the record no longer names the killed worker's hold: it ended before the kill, and no holder was lost.
    """
    process, token = await _hold(stack, session_id)
    stack.kill(process)
    left = stored_holder(stack, session_id)
    if left != token:
        raise RuntimeError(f"session {session_id} lost no holder with {process}: its hold ended before the kill")
    return process


async def lose_the_holder(stack: TaiStack, session_id: str) -> None:
    """Kill the worker holding the session outright, then respawn it."""
    stack.restart(await kill_the_holder(stack, session_id))


def worker_log_size(stack: TaiStack, process: str) -> int:
    """The size of ``process``'s log now: where what it writes from here begins."""
    return stack.process(process).log_size()


def worker_log_since(stack: TaiStack, process: str, offset: int) -> str:
    """What ``process`` wrote to its log from ``offset`` on."""
    return stack.process(process).log_since(offset)


def begin_the_worker_s_stop(stack: TaiStack, process: str) -> asyncio.Future[None]:
    """Stop ``process`` as its process manager does, a SIGTERM; the stop, done once it exited."""
    handle = stack.process(process)
    return asyncio.ensure_future(asyncio.to_thread(handle.terminate, sigterm_grace=STOP_GRACE))


async def wait_for_the_app_s_stop(stack: TaiStack, process: str, offset: int) -> None:
    """Return once ``process``'s app began its stop: ``APP_STOP_LINE`` in its log from ``offset`` on."""

    async def stopping() -> bool:
        return APP_STOP_LINE in worker_log_since(stack, process, offset)

    await wait_for_async(stopping, deadline=STOP_GRACE, message="the worker's app never began its stop")


def respawn_after_the_engine_ended_it(stack: TaiStack) -> None:
    """Wait for the worker the fake kind ended, then respawn it: the kind runs in the worker holding its session and
    ends that one, so the process that ended is the holder's."""

    def ended() -> str | None:
        return next((name for name in deployment_processes(stack) if not stack.process(name).is_running()), None)

    stack.restart(wait_for(ended, deadline=60.0, message="the fake kind never ended its worker"))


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
    "kill_the_holder",
    "lose_the_holder",
    "port_beside",
    "respawn_after_the_engine_ended_it",
    "send_abandoned",
    "wait_for_the_app_s_stop",
    "worker_log_since",
    "worker_log_size",
]
