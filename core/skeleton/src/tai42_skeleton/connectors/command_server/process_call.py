"""One use of a command server's process on this worker, and the end of a title's processes here.

Every process of a worker is pooled on its serving loop, so a call from any loop of the worker finds
it. A child process with no serving loop pools its own on the loop that calls.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable

import mcp.types
from tai42_contract.errors import ClientConnectError, ClientDisconnectedError
from tai42_kit.clients import client_ctx

from tai42_skeleton.app.instance import bound_serving_loop
from tai42_skeleton.app.lifecycle.state import run_on_serving_loop
from tai42_skeleton.connectors.command_server.server_process import (
    ServerProcess,
    ServerProcessClient,
    ServerStart,
    start_lifetime,
)
from tai42_skeleton.tools.mcp_start import StartId, outcome_text, start_listing

logger = logging.getLogger(__name__)


async def use_server_process[T](
    start: ServerStart, use: Callable[[ServerProcess], Awaitable[T]], *, wait: float | None
) -> T:
    """Run ``use`` on the process of ``start``, started where this worker runs none, and keep its session awake.

    ``use`` runs on the serving loop. ``wait`` bounds the wait for a start, which goes on without its
    caller: :class:`~tai42_skeleton.tools.mcp_start.McpStartPending` is raised where it ends first,
    and ``None`` waits the start out. A refused start raises the refusal and a failed one
    :class:`ClientConnectError`; a process lost before the request went out raises
    :class:`~tai42_contract.errors.ClientRequestNotRunError`, and the next use starts another.
    """
    return await run_on_serving_loop(bound_serving_loop(), functools.partial(_use_here, start, use, wait=wait))


async def _use_here[T](start: ServerStart, use: Callable[[ServerProcess], Awaitable[T]], *, wait: float | None) -> T:
    await _in_flight(functools.partial(_pooled, start), start, act="start", wait=wait)
    async with client_ctx(ServerProcessClient, start=start) as process:
        if not isinstance(process, ServerProcess):
            raise TypeError("the pool of server processes creates no other client")
        await process.sandbox_session.touch()
        return await use(process)


async def list_server_process(start: ServerStart) -> list[mcp.types.Tool]:
    """The tools of the server of ``start``, listed by its process here, started where this worker runs none.

    One listing per process runs at a time, whoever waits for it, and goes on without its caller. A
    process lost before it answered is started anew and asked once more. Raises as
    :func:`use_server_process` does.
    """
    return await _in_flight(functools.partial(_listed, start), start, act="listing", wait=None)


async def _listed(start: ServerStart) -> list[mcp.types.Tool]:
    async def ask(process: ServerProcess) -> list[mcp.types.Tool]:
        return await process.list_tools()

    try:
        return await use_server_process(start, ask, wait=None)
    except ClientConnectError:
        raise
    except ClientDisconnectedError:
        logger.warning("MCP server %r was gone when its tools were asked: starting it anew", start.title)
        return await use_server_process(start, ask, wait=None)


async def _pooled(start: ServerStart) -> None:
    async with client_ctx(ServerProcessClient, start=start):
        pass


async def _in_flight[T](run: Callable[[], Awaitable[T]], start: ServerStart, *, act: str, wait: float | None) -> T:
    """Run ``run`` within the start budget, one per ``act`` and process at a time, whoever waits for it."""
    try:
        return await start_listing(
            run,
            title=start.title,
            key=(ServerProcessClient, act, ServerProcessClient().pool_key(start=start)),
            wait=wait,
            lifetime=start_lifetime(start.asking.server),
            on_late_outcome=late_start_logged(start.title),
        )
    except TimeoutError as exc:
        raise ClientConnectError(str(exc)) from exc


def late_start_logged(title: str) -> Callable[[StartId, object], None]:
    """The hook that logs how a start of the server ``title`` ended after its caller stopped waiting."""

    def late(_start: StartId, outcome: object) -> None:
        if isinstance(outcome, BaseException):
            logger.warning(
                "MCP server %r did not start, after its caller stopped waiting: %s", title, outcome_text(outcome)
            )
        else:
            logger.info("MCP server %r started after its caller stopped waiting", title)

    return late


async def end_server_processes(title: str) -> None:
    """End every process of the server ``title`` on this worker; one in use ends with its last use."""
    await run_on_serving_loop(
        bound_serving_loop(),
        functools.partial(ServerProcessClient().close_where, lambda identity: identity["title"] == title),
    )
