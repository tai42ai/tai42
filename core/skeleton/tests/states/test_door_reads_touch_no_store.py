"""A door lookup, the chokepoint's door validation and a tool's read of its thread touch no store.

Every pooled client, a direct Postgres connect and every method of the states service's store are
made to raise for the test, so any store access on these paths fails it.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, NoReturn, cast

import psycopg
import pytest
from tai42_contract.doors import DoorDeclaration
from tai42_contract.states import StateContext
from tai42_contract.states.models import WriteOrigin
from tai42_kit.clients.base import PooledClient
from tai42_kit.doors import lookup_door
from tests._held_door import held_door

from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.states.service import StatesService

_PROBE_NO_STORE_DOOR = DoorDeclaration(name="probe:no-store", identity="record", thread="session", owner="probe.owner")


def _touched(*_args: object, **_kwargs: object) -> NoReturn:
    raise AssertionError("a store was touched")


class _UntouchableStore:
    def __getattr__(self, name: str) -> NoReturn:
        raise AssertionError(f"the states store was touched: {name}")


@pytest.fixture(autouse=True)
def _no_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every client and connect seam raises; the probe door is held in the committed generation for the test."""
    monkeypatch.setattr(PooledClient, "current", _touched)
    monkeypatch.setattr(PooledClient, "_create", _touched)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", _touched)
    with held_door(_PROBE_NO_STORE_DOOR):
        yield


def test_a_door_lookup_touches_no_store() -> None:
    assert lookup_door(_PROBE_NO_STORE_DOOR.name) is _PROBE_NO_STORE_DOOR


def test_the_chokepoint_door_validation_touches_no_store() -> None:
    service = StatesService(store=cast("Any", _UntouchableStore()))
    with state_context(StateContext(door=_PROBE_NO_STORE_DOOR.name, candidates=None, thread="thread-1", actor="alice")):
        completed = service._complete_origin(WriteOrigin(consumer="run"))  # pyright: ignore[reportPrivateUsage]
    assert completed.door == _PROBE_NO_STORE_DOOR.name


async def test_a_tool_read_of_its_thread_touches_no_store() -> None:
    with state_context(StateContext(door=_PROBE_NO_STORE_DOOR.name, candidates=None, thread="thread-1", actor="alice")):
        context = current_state_context()
        assert context is not None
        assert context.thread == "thread-1"
