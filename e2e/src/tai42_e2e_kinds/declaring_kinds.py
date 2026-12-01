"""The fake kinds whose declarations the platform reads when it calls them: the engine hosts, the state lifetime and
the removal of a session, each answered on the kind's own terms over the scripted engine.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from itertools import count

from tai42_contract.app import tai42_app
from tai42_contract.sessions import SessionRecord

from tai42_e2e_kinds.engine import ScriptedKind
from tai42_e2e_kinds.names import (
    HOSTLESS_KIND,
    LATE_HOSTS_KIND,
    LONG_STATE_KIND,
    LONG_STATE_SECONDS,
    ONCE_REMOVING_KIND,
    REMOVING_KIND,
    SHORT_STATE_KIND,
    SHORT_STATE_SECONDS,
    ZERO_STATE_KIND,
)


class HostlessKind(ScriptedKind):
    """A kind whose engine hosts' declaration raises at every read."""

    def engine_hosts(self) -> list[str]:
        raise RuntimeError("the engine's hosts are unknown")


class LateHostsKind(ScriptedKind):
    """A kind whose engine hosts' declaration answers the open's route and raises at the holder's read after it.

    One worker reads it twice per open, the route first, so every second read raises.
    """

    def __init__(self, name: str) -> None:
        super().__init__(name, credential_settings=[])
        self._reads = count(1)

    def engine_hosts(self) -> list[str]:
        if next(self._reads) % 2 == 0:
            raise RuntimeError("the engine's hosts went away")
        return []


class StatefulKind(ScriptedKind):
    """A kind declaring how long its state of a session lives."""

    def __init__(self, name: str, seconds: int) -> None:
        super().__init__(name, credential_settings=[])
        self._seconds = seconds
        self.state_lifetime_seconds: Callable[[], int] | None = self._lifetime

    def _lifetime(self) -> int:
        return self._seconds


class RemovingKind(ScriptedKind):
    """A kind whose removal of a session raises at its first call for that session and succeeds after."""

    def __init__(self, name: str) -> None:
        super().__init__(name, credential_settings=[])
        self._refused: set[str] = set()
        self.remove: Callable[[SessionRecord], Awaitable[None]] | None = self._remove

    async def _remove(self, record: SessionRecord) -> None:
        if record.id not in self._refused:
            self._refused.add(record.id)
            raise RuntimeError(f"the engine kept its state of {record.id}")


class OnceRemovingKind(ScriptedKind):
    """A kind whose removal of a session succeeds at its first call for that session and raises at every later one."""

    def __init__(self, name: str) -> None:
        super().__init__(name, credential_settings=[])
        self._removed: set[str] = set()
        self.remove: Callable[[SessionRecord], Awaitable[None]] | None = self._remove

    async def _remove(self, record: SessionRecord) -> None:
        if record.id in self._removed:
            raise RuntimeError(f"the engine's state of {record.id} was removed already")
        self._removed.add(record.id)


tai42_app.agent_kinds.register(HostlessKind(HOSTLESS_KIND, credential_settings=[]))
tai42_app.agent_kinds.register(LateHostsKind(LATE_HOSTS_KIND))
tai42_app.agent_kinds.register(StatefulKind(SHORT_STATE_KIND, SHORT_STATE_SECONDS))
tai42_app.agent_kinds.register(StatefulKind(LONG_STATE_KIND, LONG_STATE_SECONDS))
tai42_app.agent_kinds.register(StatefulKind(ZERO_STATE_KIND, 0))
tai42_app.agent_kinds.register(RemovingKind(REMOVING_KIND))
tai42_app.agent_kinds.register(OnceRemovingKind(ONCE_REMOVING_KIND))
