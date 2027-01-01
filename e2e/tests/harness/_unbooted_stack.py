"""A stack that boots nothing, for the tests of what the harness reads off a stack."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from tai42_e2e import Infra
from tai42_e2e.pg import PostgresAdmin
from tai42_e2e.procs import ProcessHandle
from tai42_e2e.redisx import RedisAdmin
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.topology import StackConfig, Topology
from tai42_e2e.variants import BusWorker, resolve_variants

from ._resources_support import never_booted_resources

_NOWHERE = Path("never-booted")


def unserved_infra(settings: HarnessSettings) -> Infra:
    """The infra of ``settings``, whose admin clients never connect."""
    return Infra(
        settings=settings,
        redis=RedisAdmin("127.0.0.1", 1),
        pg=PostgresAdmin(settings),
        variants=resolve_variants(settings),
    )


def unbooted_config(
    *,
    name: str = "unbooted",
    topology: Topology = Topology.MULTIWORKER,
    env: dict[str, str] | None = None,
    workers: int = 1,
    run_backend: bool = False,
) -> StackConfig:
    """A config with no manifest, for a stack that renders none."""
    return StackConfig(
        name=name, topology=topology, manifest={}, env=env or {}, workers=workers, run_backend=run_backend
    )


class StandingProcess(ProcessHandle):
    """A process that reads as running under ``pid``, with none behind it."""

    def __init__(self, name: str, pid: int) -> None:
        super().__init__(name=name, argv=[], cwd=_NOWHERE, env={}, log_path=_NOWHERE)
        self._standing_pid = pid

    @property
    def pid(self) -> int:
        return self._standing_pid

    def poll(self) -> int | None:
        return None

    def terminate(self, *, sigterm_grace: float = 10.0) -> None:
        """Nothing runs."""


class UnbootedStack(TaiStack):
    """A stack whose census is the rows ``read_census`` gives."""

    def __init__(
        self,
        config: StackConfig,
        settings: HarnessSettings,
        *,
        read_census: Callable[[], list[BusWorker]] = list,
    ) -> None:
        super().__init__(config, unserved_infra(settings), never_booted_resources(), _NOWHERE)
        self._read_census = read_census

    def census(self) -> list[BusWorker]:
        return self._read_census()
