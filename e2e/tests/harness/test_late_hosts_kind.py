"""The fake kind whose engine hosts raise at the holder's read alone, however many other reads come between."""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sessions import AgentTemplate
from tai42_skeleton.app.server import TaiMCP

if TYPE_CHECKING:
    from tai42_e2e_kinds.declaring_kinds import LateHostsKind

pytestmark = pytest.mark.needs("no-stack")

_TEMPLATE = AgentTemplate(name="assistant", version=1, kind="late", instructions="")


def _late_hosts_kind() -> LateHostsKind:
    """A fresh kind; the module registers its own kinds at import, which takes a bound app."""
    with tai42_app.bound(TaiMCP(name="e2e-late-hosts-kind")):
        module = importlib.import_module("tai42_e2e_kinds.declaring_kinds")
    kind: LateHostsKind = module.LateHostsKind("late")
    return kind


async def test_every_read_but_the_holder_s_answers_however_many_come_before_it() -> None:
    kind = _late_hosts_kind()

    async def route_or_build() -> list[str]:
        return kind.engine_hosts()

    async def holder() -> list[str]:
        kind.environment(_TEMPLATE)
        assert await asyncio.create_task(route_or_build()) == []
        return kind.engine_hosts()

    for _ in range(3):
        assert await asyncio.create_task(route_or_build()) == []
    with pytest.raises(RuntimeError, match=r"^the engine's hosts went away$"):
        await asyncio.create_task(holder())
    assert await asyncio.create_task(route_or_build()) == []
    with pytest.raises(RuntimeError, match=r"^the engine's hosts went away$"):
        await asyncio.create_task(holder())


async def test_its_environment_read_outside_a_task_is_refused() -> None:
    kind = _late_hosts_kind()
    loop = asyncio.get_running_loop()
    read: asyncio.Future[BaseException | None] = loop.create_future()

    def outside_a_task() -> None:
        try:
            kind.environment(_TEMPLATE)
        except RuntimeError as refused:
            read.set_result(refused)
        else:
            read.set_result(None)

    loop.call_soon(outside_a_task)
    refused = await read
    assert str(refused) == "the kind's environment is read outside a task"
