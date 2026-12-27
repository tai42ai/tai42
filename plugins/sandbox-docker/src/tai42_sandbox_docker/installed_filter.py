"""The engine's packet filter as one event loop's serving generation holds it, and the helper that writes it.

The filter lives in the engine daemon's network namespace, which an engine restart recreates
empty. Each start and build asks the engine whether the filter stands. The engine's event stream is
held open beside it, and its end is read as the filter gone: a connection that died in silence never
ends it. A loop's generation holds, per engine, one lock its acts take once each, the stream, and the reach it takes
the filter to stand with. The helper is a one-shot container on the daemon's own network
namespace, root and holding ``NET_ADMIN``, that runs one script.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import aiohttp  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import SandboxError
from tai42_kit.loop_bound import LoopRegistryMap, ResourceRegistry
from tai42_kit.loop_bound.registry import CleanupFn
from tai42_kit.loop_closing import loop_is_closing
from tai42_kit.sandbox import PRESENCE_MARKER
from tai42_kit.sandbox.network import ReachPolicy
from tai42_kit.utils.uncancellable_wait import finish_after_failure

from tai42_sandbox_docker.engine_connection import EngineConnection, engine_response
from tai42_sandbox_docker.netfilter import JUMPS_SCRIPT, RESOLVERS_SCRIPT, install_script, jumps_stand, parse_resolvers

logger = logging.getLogger(__name__)

_FAILED = "the engine's filter could not be programmed"

# The bound on removing a helper container once its run failed or was cancelled.
_HELPER_REMOVAL_SECONDS = 30.0

# Only the daemon's own events: a container's would cross the wire for nothing.
_EVENT_FILTERS = json.dumps({"type": ["daemon"]})


def helper_config(image: str, script: str) -> dict[str, Any]:
    """The create payload of a helper container that runs ``script`` under ``sh``.

    The image's own user may hold no capability, so the helper runs as root.
    """
    return {
        "Image": image,
        "User": "0:0",
        "Entrypoint": ["sh", "-c"],
        "Cmd": [script],
        "Labels": dict(PRESENCE_MARKER),
        "HostConfig": {"NetworkMode": "host", "CapAdd": ["NET_ADMIN"]},
    }


async def run_helper(docker: Any, engine: EngineConnection, image: str, script: str) -> str:
    """Run ``script`` in a helper container of ``image`` and return its stdout; the container is removed after.

    A non-zero exit raises with the script's stderr.
    """
    async with engine.typed_errors():
        container = await docker.containers.create(helper_config(image, script))
        try:
            await container.start()
            status = await container.wait()
            stdout = "".join(await container.log(stdout=True))
            stderr = "".join(await container.log(stderr=True))
        except (asyncio.CancelledError, Exception) as failed:
            await finish_after_failure(
                container.delete(force=True),
                failed,
                timeout_seconds=_HELPER_REMOVAL_SECONDS,
                what=f"the removal of the helper container {container.id}",
            )
        await container.delete(force=True)
    if status["StatusCode"] != 0:
        raise SandboxError(f"{_FAILED}: {stderr.strip()}")
    return stdout


@dataclass(frozen=True)
class FilterWriter:
    """What writes one engine's filter: the engine's client and connection, the helper image, the internal ranges."""

    docker: Any
    engine: EngineConnection
    image: str
    internal_cidrs: Sequence[str]

    async def run(self, script: str) -> str:
        """Run ``script`` in a helper container on the engine."""
        return await run_helper(self.docker, self.engine, self.image, script)


class InstalledFilter:
    """One engine's filter as one event loop's generation holds it: its lock, its event stream, its reach.

    ``installed_reach`` is the reach this holder takes the filter to stand with, ``None`` where it is
    not known to stand. An install that holds sets it to the reach it wrote; a ``forked`` hold that
    finds every tier's jump standing sets it to the reach asked, which the engine's filter may not
    hold. It is cleared by the stream's end, by a call that finds the daemon gone and by an install's
    start.
    """

    def __init__(self, engine_name: str) -> None:
        """Hold nothing yet for the engine ``engine_name``: no stream, the filter not known to stand."""
        self._engine_name = engine_name
        self.lock = asyncio.Lock()
        self.installed_reach: ReachPolicy | None = None
        self._stream: asyncio.Task[None] | None = None
        self._closing = False

    @property
    def stream_open(self) -> bool:
        """Whether the engine's event stream is open."""
        return self._stream is not None and not self._stream.done()

    async def install(self, writer: FilterWriter, reach: ReachPolicy) -> None:
        """Write the whole filter for ``reach`` by ``writer``; the caller holds :attr:`lock`.

        The stream is opened first where it has ended. The filter is taken to stand only where the
        stream is still open after the write: an engine that restarted meanwhile is written once
        more, and a second restart fails the install.
        """
        self.installed_reach = None
        for _ in range(2):
            await self._open_stream_where_ended(writer)
            resolvers = parse_resolvers(await writer.run(RESOLVERS_SCRIPT))
            await writer.run(install_script(resolvers, writer.internal_cidrs, reach))
            if self.stream_open:
                self.installed_reach = reach
                return
        raise SandboxError(f"{_FAILED}: the engine restarted during the install")

    async def ensure_installed(self, writer: FilterWriter, reach: ReachPolicy, *, forked: bool) -> None:
        """Install the filter for ``reach`` where it does not stand with it; the caller holds :attr:`lock`.

        A filter this holder wrote for ``reach`` is asked of the engine at every call: it stands where every
        tier's jump does. A process ``forked`` from the one its provider was made in may hold a reach older
        than the filter standing: where every jump stands, it is taken as it is and nothing is written.
        """
        if forked or self.installed_reach == reach:
            await self._open_stream_where_ended(writer)
            if jumps_stand(await writer.run(JUMPS_SCRIPT)) and self.stream_open:
                self.installed_reach = reach
                return
        await self.install(writer, reach)

    async def close(self) -> None:
        """End the event stream; an end made here is no sign of the engine and is not logged."""
        self._closing = True
        stream = self._stream
        if stream is not None and not stream.done():
            stream.cancel()
            await asyncio.wait([stream])

    async def _open_stream_where_ended(self, writer: FilterWriter) -> None:
        """Open the engine's event stream unless it is open; it is open once the engine has answered."""
        if self.stream_open:
            return
        opened: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._stream = asyncio.create_task(
            self._read_stream(writer.docker, opened), name=f"engine events {self._engine_name}"
        )
        try:
            async with writer.engine.typed_errors():
                await opened
        except BaseException:
            self._stream.cancel()
            self._stream = None
            raise

    async def _read_stream(self, docker: Any, opened: asyncio.Future[None]) -> None:
        """Read the event stream to its end and clear :attr:`installed_reach`; ``opened`` takes its open's outcome."""
        try:
            async with engine_response(
                docker,
                "events",
                params={"filters": _EVENT_FILTERS},
                timeout=aiohttp.ClientTimeout(total=None, sock_read=None),
            ) as response:
                opened.set_result(None)
                async for _ in response.content.iter_any():
                    pass
        except Exception as exc:
            if not opened.done():
                opened.set_exception(exc)
                return
            ended = repr(exc)
        else:
            ended = "the engine closed it"
        self.installed_reach = None
        if not self._closing:
            logger.warning(
                "the event stream of the Docker engine %s ended (%s): its filter is taken as gone and the next "
                "container start or build installs it",
                self._engine_name,
                ended,
            )


class InstalledFilterRegistry(ResourceRegistry):
    """One event loop's generation's installed filters, one per engine, each closed with the generation."""

    async def installed_filter(self, engine_name: str) -> InstalledFilter:
        """The filter of the engine ``engine_name``, made on its first use."""

        async def _make() -> tuple[InstalledFilter, CleanupFn]:
            installed = InstalledFilter(engine_name)
            return installed, installed.close

        return await self._get_or_init_resource(engine_name, _make)

    def standing(self, engine_name: str) -> InstalledFilter | None:
        """The filter of the engine ``engine_name`` where one was made, without making one."""
        held = self._resources.get(engine_name)
        return None if held is None else held[0]


_registries: LoopRegistryMap[InstalledFilterRegistry] = LoopRegistryMap(InstalledFilterRegistry)


async def installed_filter(engine_name: str) -> InstalledFilter:
    """The running loop's generation's filter of the engine ``engine_name``."""
    return await _registries.current().installed_filter(engine_name)


def forget_installed_filter(engine_name: str) -> None:
    """Take the running loop's filter of the engine ``engine_name`` as gone, where one is held."""
    # A loop its end has marked closing serves no lease again, so no act reads its installed reach.
    if loop_is_closing(asyncio.get_running_loop()):
        return
    held = _registries.current().standing(engine_name)
    if held is not None:
        held.installed_reach = None
