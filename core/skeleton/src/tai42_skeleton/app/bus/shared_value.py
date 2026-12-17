"""The fleet's shared values: a named text every worker of the fleet reads and writes.

On a bus with Redis a value is one key under the bus's key root (``{key_root}:bus:shared:{name}``), with no TTL:
it lives until the next write of its name or a flush of the Redis. On
:meth:`~tai42_skeleton.app.bus.WorkerBus.local` — one process, the whole fleet — the values live in the bus, for
the life of the process. The bus knows nothing of what a value means: its name and its meaning are the caller's.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from tai42_kit.clients.impl.redis import RedisClient

if TYPE_CHECKING:
    from tai42_skeleton.app.bus_settings import BusSettings

# The seam-package object this submodule reads ``client_ctx`` through at call time, so a
# ``monkeypatch.setattr`` on the ``tai42_skeleton.app.bus`` alias bites the pooled
# connection opened here. Captured as this package instance's own object.
_pkg = sys.modules["tai42_skeleton.app.bus"]


class WorkerBusSharedValueMixin:
    """The shared values of :class:`~tai42_skeleton.app.bus.WorkerBus`: :meth:`shared_value`, :meth:`share_value`."""

    if TYPE_CHECKING:
        # Supplied by the composed WorkerBus (set in WorkerBus.__init__).
        _settings: BusSettings
        _local: bool
        _shared_values: dict[str, str]

    async def shared_value(self, name: str) -> str | None:
        """The value the fleet holds under ``name``; ``None`` when none is held.

        On an outage it raises one of :data:`~tai42_skeleton.app.bus.models.TRANSPORT_ERRORS`.
        """
        if self._local:
            return self._shared_values.get(name)
        async with _pkg.client_ctx(RedisClient, self._settings.redis) as conn:
            value = await conn.get(self._settings.shared_value_key(name))
        return value.decode() if isinstance(value, bytes) else value

    async def share_value(self, name: str, value: str) -> None:
        """Hold ``value`` under ``name`` for every worker of the fleet, in place of the value held before.

        On an outage it raises one of :data:`~tai42_skeleton.app.bus.models.TRANSPORT_ERRORS`.
        """
        if self._local:
            self._shared_values[name] = value
            return
        async with _pkg.client_ctx(RedisClient, self._settings.redis) as conn:
            await conn.set(self._settings.shared_value_key(name), value)


__all__ = ["WorkerBusSharedValueMixin"]
