"""The ownership completer's pass: one at a time by its lock, each owed act taken at its turn, a failure its own."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.ownership import completer


@pytest.fixture
def owed(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    done: dict[str, list[Any]] = {"told": [], "marked": [], "completed": [], "taken": [], "steps": []}
    lapsed = {
        "transfers": [SimpleNamespace(id="t-1", kind="gadgets"), SimpleNamespace(id="t-2", kind="gadgets")],
        "ends": [SimpleNamespace(id="e-1"), SimpleNamespace(id="e-2")],
    }

    def taker(acts: str) -> Any:
        async def take(holder: str, passed: list[str]) -> Any:
            done["taken"].append((acts, holder, list(passed)))
            act = next((act for act in lapsed[acts] if act.id not in passed), None)
            done["steps"].append(f"take {act.id if act else None}")
            return act

        return take

    async def tell(row: Any, noun: str) -> None:
        done["steps"].append(f"work {row.id}")
        if row.id == "t-1":
            raise ConnectionError("feed store down")
        done["told"].append((row.id, noun))

    async def mark(row_id: str, holder: str) -> bool:
        done["marked"].append(row_id)
        return True

    async def complete(row: Any, holder: str) -> None:
        done["steps"].append(f"work {row.id}")
        if row.id == "e-1":
            raise RuntimeError("vendor down")
        done["completed"].append(row.id)

    registration = SimpleNamespace(kind=SimpleNamespace(noun=SimpleNamespace(one="gadget")))
    monkeypatch.setattr(
        completer,
        "instance",
        SimpleNamespace(app=SimpleNamespace(ownership=SimpleNamespace(registration=lambda key: registration))),
    )
    monkeypatch.setattr(completer, "take_untold_transfer", taker("transfers"))
    monkeypatch.setattr(completer, "take_owed_end", taker("ends"))
    monkeypatch.setattr(completer, "tell_former_owner", tell)
    monkeypatch.setattr(completer, "mark_transfer_told", mark)
    monkeypatch.setattr(completer, "complete_end", complete)
    monkeypatch.setattr(completer, "component_store_configured", lambda _component: True)
    return done


async def test_a_pass_completes_every_owed_act_and_logs_each_failure_as_its_own(
    owed: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def taken(_interval: int) -> bool:
        return True

    monkeypatch.setattr(completer, "_complete_lock", taken)
    with caplog.at_level(logging.ERROR, logger=completer.__name__):
        await completer.complete_once()

    assert owed["told"] == [("t-2", "gadget")]
    assert owed["marked"] == ["t-2"]
    assert owed["completed"] == ["e-2"]
    assert owed["steps"] == [
        "take t-1",
        "work t-1",
        "take t-2",
        "work t-2",
        "take None",
        "take e-1",
        "work e-1",
        "take e-2",
        "work e-2",
        "take None",
    ]
    assert [(kind, passed) for kind, _, passed in owed["taken"]] == [
        ("transfers", []),
        ("transfers", ["t-1"]),
        ("transfers", ["t-1", "t-2"]),
        ("ends", []),
        ("ends", ["e-1"]),
        ("ends", ["e-1", "e-2"]),
    ]
    assert len({holder for _, holder, _ in owed["taken"]}) == 1
    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "ownership completer: transfer t-1 is not yet told; a later interval retries",
        "ownership completer: principal end e-1 is not complete; a later interval retries",
    ]


async def test_a_pass_another_worker_runs_takes_nothing(
    owed: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def held(_interval: int) -> bool:
        return False

    monkeypatch.setattr(completer, "_complete_lock", held)
    await completer.complete_once()
    assert owed["taken"] == []


async def test_the_loop_passes_once_per_interval_and_a_failed_pass_waits_for_the_next(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    passes: list[int] = []
    second = asyncio.Event()

    async def complete_once() -> None:
        passes.append(len(passes) + 1)
        if len(passes) == 1:
            raise ConnectionError("store down")
        second.set()

    monkeypatch.setattr(completer, "ownership_complete_settings", lambda: SimpleNamespace(interval_seconds=0.01))
    monkeypatch.setattr(completer, "complete_once", complete_once)
    with caplog.at_level(logging.ERROR, logger=completer.__name__):
        loop = asyncio.create_task(completer.run_ownership_complete_loop())
        await asyncio.wait_for(second.wait(), WAIT_TIMEOUT_S)
        loop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop

    assert passes[:2] == [1, 2]
    assert [record.getMessage() for record in caplog.records] == [
        "ownership completer failed; the loop restarts at the next tick"
    ]
