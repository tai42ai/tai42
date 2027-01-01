"""An in-memory config manager holding only an env, and the reload admin that reports on it."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from tests.config.fake_pipeline import run_store_steps

from .._fakes.mcp_listing import no_mcp_listing
from .._fakes.write_span import ExclusiveWriteStore


class EnvConfigStore(ExclusiveWriteStore):
    """A config manager whose env lives in memory, recording each env write in ``written``; it preserves no manifest."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        super().__init__()
        self.env: dict[str, str] = env if env is not None else {}
        self.written: list[dict[str, str]] = []

    def read_env(self) -> dict[str, str]:
        return self.env

    def read_manifest_preserved(self) -> dict[str, str]:
        return {}

    def read_defaults_manifest_preserved(self) -> dict[str, str]:
        return {}

    def write_env(self, config: dict[str, str]) -> None:
        self.written.append(config)
        self.env = {**self.env, **config}


class EnvReloadAdmin:
    """A reload admin answering ``ok`` with the store's env size; it counts reloads and keeps the last one's loop."""

    def __init__(self, store: EnvConfigStore) -> None:
        self._store = store
        self.reloads = 0
        self.reload_loop: asyncio.AbstractEventLoop | None = None

    async def reload_config(self) -> dict[str, Any]:
        self.reloads += 1
        self.reload_loop = asyncio.get_running_loop()
        return {"status": "ok", "env_keys": len(self._store.env), "awaiting_respawn": []}

    async def reload_from(
        self, env: Mapping[str, str], *_args: object, persist: Any = None, settled: Any = None, **_kwargs: object
    ) -> dict[str, Any]:
        answer = {**await self.reload_config(), "env_keys": len(env)}
        await run_store_steps(persist, settled)
        return answer

    served_mcp_names = staticmethod(no_mcp_listing)
