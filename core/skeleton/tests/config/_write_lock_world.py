"""A shared config store logging each persist, the config services over it, and the write entries a test
drives through them, with a hook awaited inside the held-unpick listing."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any, cast

import pytest
from tai42_contract.presets import PresetBody
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import instance
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.service import ConfigService

from .._fakes.bus import FakeBus
from .._worker_bus import disable_bus
from .._writer_exit_edge import admit_change
from .fake_pipeline import FakeConfigStore, FakeLiveSurfaceChecks, FakeReloadAdmin

GONE_MARKER = {"X-Race": "!ENV ${M_GONE}"}


def m_server_manifest(url: str = "http://x") -> dict[str, Any]:
    # ``M_PICK`` picks the ``m`` server's tool, so an env write that repoints it runs the
    # held-unpick check; ``M_GONE`` is stored and live, and the profile below omits it.
    return {"mcp": [{"title": "m", "config": {"url": url}, "include": ["!ENV ${M_PICK}"]}]}


def add_gone_marker(document: dict[str, Any]) -> None:
    document["mcp"][0]["config"]["headers"] = dict(GONE_MARKER)


def set_secret_marker(document: dict[str, Any]) -> None:
    document["mcp"][0]["config"]["headers"] = {"X-Secret": "!ENV ${SEC}"}


class LoggingStore(FakeConfigStore):
    """A store that logs each persisting call, in order, into a shared list."""

    def __init__(self, log: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._log = log

    def mutate_manifest(self, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        persisted = super().mutate_manifest(mutator)
        self._log.append("mutate_manifest")
        return persisted

    def replace_manifest(self, document: dict[str, Any]) -> dict[str, Any]:
        self._log.append("replace_manifest")
        return super().replace_manifest(document)

    def write_env(self, config: dict[str, str]) -> None:
        self._log.append("write_env")
        super().write_env(config)

    def replace_env(self, config: dict[str, str]) -> None:
        self._log.append("replace_env")
        super().replace_env(config)


class WriteLockWorld:
    """A shared store, services over it, and an awaited hook run inside the held-unpick listing."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        disable_bus(monkeypatch)
        monkeypatch.setenv("M_PICK", "m_a")
        monkeypatch.setenv("M_GONE", "1")
        self.monkeypatch = monkeypatch
        self.log: list[str] = []
        self.store = LoggingStore(self.log, manifest=m_server_manifest(), env={"M_PICK": "m_a", "M_GONE": "1"})
        self.during: Callable[[], Awaitable[None]] | None = None
        self.builds: list[dict[str, str]] = []
        world = self

        async def list_active_bodies(_facet: Any) -> dict[str, PresetBody]:
            if world.during is not None:
                await world.during()
            return {}

        monkeypatch.setattr(type(instance.app.presets), "list_active_bodies", list_active_bodies)

    def service(self, *, admin: FakeReloadAdmin | None = None, bus: FakeBus | None = None) -> ConfigService:
        """The config service over this world's store.

        Its change is admitted by the stand-in writer-exit edge when one is open (:func:`admit_change`).
        """
        bus = bus or FakeBus()
        admit_change(bus)
        return ConfigService(
            config_manager=self.store,
            admin=admin or FakeReloadAdmin(),
            bus=cast("Any", bus),
            live_surface_checks=FakeLiveSurfaceChecks(),
        )

    def build(self, *, entered: asyncio.Event | None = None, release: asyncio.Event | None = None) -> Any:
        """A build that records its env, optionally blocks, then applies it to the process env."""

        async def build(env: dict[str, str], *, ownership: DeploymentOwnership) -> Epoch:
            self.builds.append(dict(env))
            if entered is not None:
                entered.set()
            if release is not None:
                await release.wait()
            # The build applies the proposed env; a stored key the profile omits leaves it.
            for key in ("M_PICK", "M_GONE"):
                if key in env:
                    self.monkeypatch.setenv(key, env[key])
                else:
                    self.monkeypatch.delenv(key, raising=False)
            return Epoch(number=0)

        return build

    async def apply_profile(self, service: ConfigService, profile_env: dict[str, str], build: Any) -> Any:
        async def save_previous(_env: dict[str, str]) -> None:
            return None

        return await service.apply_replace_env(
            profile_env,
            save_previous=save_previous,
            build_and_swap=build,
            build_and_discard=build,
        )


async def wait_reached(event: asyncio.Event, what: str) -> None:
    """Wait for ``event``; fail the test when it is not set within ``WAIT_TIMEOUT_S``."""
    try:
        await asyncio.wait_for(event.wait(), WAIT_TIMEOUT_S)
    except TimeoutError:
        pytest.fail(f"{what} was never reached")


def write_doors(world: WriteLockWorld, service: ConfigService) -> dict[str, Callable[[], Awaitable[Any]]]:
    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return {"SEC": "s"}, set_secret_marker

    return {
        "apply_change": lambda: service.apply_change(add_gone_marker),
        "apply_replace": lambda: service.apply_replace(m_server_manifest("http://y")),
        "apply_env_change": lambda: service.apply_env_change({"OTHER": "v"}),
        "apply_env_and_change": lambda: service.apply_env_and_change(prepare),
        "apply_replace_env": lambda: world.apply_profile(
            service, {"M_PICK": "m_b", "M_GONE": "1", "SEC": "s"}, world.build()
        ),
    }


class CountingSpanStore(LoggingStore):
    """A conforming store counting each entry attempt and each completed exit of its span.

    With ``hold_next_exit`` set, the next span's exit blocks its thread, still holding the span,
    until ``release_exit`` is set.
    """

    def __init__(self, log: list[str], **kwargs: Any) -> None:
        super().__init__(log, **kwargs)
        self.entering = threading.Semaphore(0)
        self.exited = threading.Semaphore(0)
        self.hold_next_exit = False
        self.exiting = threading.Event()
        self.release_exit = threading.Event()

    @contextmanager
    def exclusive_write(self) -> Iterator[None]:
        self.entering.release()
        try:
            with super().exclusive_write():
                try:
                    yield
                finally:
                    if self.hold_next_exit:
                        self.hold_next_exit = False
                        self.exiting.set()
                        if not self.release_exit.wait(WAIT_TIMEOUT_S):
                            raise TimeoutError("the test never released the span's exit")
        finally:
            self.exited.release()
