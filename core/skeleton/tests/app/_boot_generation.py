"""The process serving generation as the epoch tests stage it: a boot generation installed over a fake dispatch
slot, the stand-ins a swap builds and closes, and the generation state emptied around each test."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.clients.base import current_client_epoch

from tai42_skeleton.app import applied_env
from tai42_skeleton.app import epoch as epoch_mod
from tai42_skeleton.app import retired_generations as retired_mod
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.app.instance import build_app

# The process app, bound so the retire path's ``tool_runs`` import (which registers an
# ``on_shutdown`` handler on the bound handle) resolves; ``install_boot`` builds each
# boot generation's serving core from it.
_APP = build_app()
tai42_app.bind(_APP)


class SentinelServingApp:
    """A distinct ASGI-callable stand-in for a built serving app — identity + name
    let a test assert which generation the dispatch slot points at. ``core`` is the
    generation core it serves, as a real serving surface reaches its FastMCP."""

    def __init__(self, name: str, core: object | None = None) -> None:
        self.name = name
        self.core = core

    async def __call__(self, scope, receive, send) -> None:  # pragma: no cover
        raise AssertionError("sentinel serving app is never dispatched in these tests")


def serve_sentinel(name: str):
    """An async ``build_serving_app`` seam returning a named sentinel serving app."""

    async def _build(_epoch: Epoch) -> SentinelServingApp:
        return SentinelServingApp(name)

    return _build


class ClosingSupervisor:
    """A stand-in serving lifespan recording its close into ``log`` as ``entry``."""

    def __init__(self, log: list[str], entry: str = "closed") -> None:
        self.log = log
        self.entry = entry

    async def aclose(self) -> None:
        self.log.append(self.entry)


@pytest.fixture
def epoch_state_reset() -> Iterator[None]:
    """Reset the process serving generation between tests. The client epoch is a
    monotonic process counter (never reset), so assertions compare relative flips.

    The epoch tests drive ``build_and_swap_epoch`` with INJECTED no-op ``rebuild`` seams, so
    a successful build promotes EMPTY generations over the per-generation registries;
    the suite-wide ``_preserve_generation_globals`` fixture restores them after each test."""
    for name in ("_current", "_serving_slot"):
        setattr(epoch_mod, name, None)
    applied_env._loaded_env_keys = set()
    try:
        yield
    finally:
        for name in ("_current", "_serving_slot"):
            setattr(epoch_mod, name, None)
        applied_env._loaded_env_keys = set()
        retired_mod.detach_retired_generations()


def install_boot(name: str = "boot-app") -> dict:
    """Install a boot epoch with a fresh serving core over a fake dispatch slot and return that slot."""
    app_state: dict = {}
    serving = SentinelServingApp(name)
    epoch_mod._current = Epoch(number=current_client_epoch(), serving_app=serving, core=_APP._build_serving_core())
    epoch_mod._serving_slot = app_state
    app_state["app"] = serving
    return app_state
