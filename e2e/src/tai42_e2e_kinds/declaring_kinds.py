"""The fake kinds whose declarations the platform reads when it calls them: the engine hosts, the state lifetime and
the removal of a session, each answered on the kind's own terms over the scripted engine.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Awaitable, Callable

from tai42_contract.app import tai42_app
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import AgentTemplate, SessionRecord

from tai42_e2e_fixtures.probe_record import count_probe_call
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
    """A kind whose engine hosts' declaration answers every read but the holder's, which raises.

    The holder reads the kind's environment, then its engine hosts, in one task; the open's route and
    the reach's builds read the engine hosts alone.
    """

    def __init__(self, name: str) -> None:
        super().__init__(name, credential_settings=[])
        self._holding: weakref.WeakSet[asyncio.Task[object]] = weakref.WeakSet()

    def environment(self, template: AgentTemplate) -> PreparedEnvironment:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("the kind's environment is read outside a task")
        self._holding.add(task)
        return super().environment(template)

    def engine_hosts(self) -> list[str]:
        if asyncio.current_task() in self._holding:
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
    """A kind whose removal of a session raises at its first call for that session and succeeds after, the calls
    counted across every process of the deployment."""

    def __init__(self, name: str) -> None:
        super().__init__(name, credential_settings=[])
        self.remove: Callable[[SessionRecord], Awaitable[None]] | None = self._remove

    async def _remove(self, record: SessionRecord) -> None:
        if await count_probe_call(f"remove:{self.name}:{record.id}") == 1:
            raise RuntimeError(f"the engine kept its state of {record.id}")


class OnceRemovingKind(ScriptedKind):
    """A kind whose removal of a session succeeds at its first call for that session and raises at every later one,
    the calls counted across every process of the deployment."""

    def __init__(self, name: str) -> None:
        super().__init__(name, credential_settings=[])
        self.remove: Callable[[SessionRecord], Awaitable[None]] | None = self._remove

    async def _remove(self, record: SessionRecord) -> None:
        if await count_probe_call(f"remove:{self.name}:{record.id}") > 1:
            raise RuntimeError(f"the engine's state of {record.id} was removed already")


tai42_app.agent_kinds.register(HostlessKind(HOSTLESS_KIND, credential_settings=[]))
tai42_app.agent_kinds.register(LateHostsKind(LATE_HOSTS_KIND))
tai42_app.agent_kinds.register(StatefulKind(SHORT_STATE_KIND, SHORT_STATE_SECONDS))
tai42_app.agent_kinds.register(StatefulKind(LONG_STATE_KIND, LONG_STATE_SECONDS))
tai42_app.agent_kinds.register(StatefulKind(ZERO_STATE_KIND, 0))
tai42_app.agent_kinds.register(RemovingKind(REMOVING_KIND))
tai42_app.agent_kinds.register(OnceRemovingKind(ONCE_REMOVING_KIND))
