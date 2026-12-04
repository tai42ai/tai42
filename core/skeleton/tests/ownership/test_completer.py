"""The ownership completer's pass: one at a time by its lock, every owed act taken, a failure that act's alone."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.ownership import completer


@pytest.fixture
def owed(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    done: dict[str, list[Any]] = {"told": [], "marked": [], "completed": [], "taken": []}

    async def take_transfers(holder: str) -> list[Any]:
        done["taken"].append(("transfers", holder))
        return [SimpleNamespace(id="t-1", kind="gadgets"), SimpleNamespace(id="t-2", kind="gadgets")]

    async def take_ends(holder: str) -> list[Any]:
        done["taken"].append(("ends", holder))
        return [SimpleNamespace(id="e-1"), SimpleNamespace(id="e-2")]

    async def tell(row: Any, noun: str) -> None:
        if row.id == "t-1":
            raise ConnectionError("feed store down")
        done["told"].append((row.id, noun))

    async def mark(row_id: str, holder: str) -> bool:
        done["marked"].append(row_id)
        return True

    async def complete(row: Any, holder: str) -> None:
        if row.id == "e-1":
            raise RuntimeError("vendor down")
        done["completed"].append(row.id)

    registration = SimpleNamespace(kind=SimpleNamespace(noun=SimpleNamespace(one="gadget")))
    monkeypatch.setattr(
        completer,
        "instance",
        SimpleNamespace(app=SimpleNamespace(ownership=SimpleNamespace(registration=lambda key: registration))),
    )
    monkeypatch.setattr(completer, "take_untold_transfers", take_transfers)
    monkeypatch.setattr(completer, "take_owed_ends", take_ends)
    monkeypatch.setattr(completer, "tell_former_owner", tell)
    monkeypatch.setattr(completer, "mark_transfer_told", mark)
    monkeypatch.setattr(completer, "complete_end", complete)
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
    assert [kind for kind, _ in owed["taken"]] == ["transfers", "ends"]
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
