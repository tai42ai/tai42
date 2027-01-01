"""The check of a recycle roll's answer accepts every way a backend's restart is named, and refuses an answer that
leaves one out, names another life or another key, or owes no exit of the serve worker."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.recycle_rolls import assert_roll_restarted_fleet

pytestmark = pytest.mark.needs("no-stack")

_KEY = "RECYCLE_KEY"
_BACKENDS = {"backend-1": 1, "backend-2": 1, "backend-3": 1}
_SERVES = {"serve-1": 1}

Roll = dict[str, Any]


def _row(name: str, status: str, *, generation: int = 1, detail: str | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "kind": name.split("-")[0],
        "status": status,
        "generation_before": generation,
        "keys": [_KEY],
        "detail": detail,
    }


def _all_skipped() -> Roll:
    """The answer of a roll every backend was restarted ahead of."""
    return {
        "recycle": [_row("serve-1", "self-deferred")],
        "skipped": list(_BACKENDS),
        "fresh": [{"name": name, "kind": "backend", "generation": 2} for name in _BACKENDS],
        "recycle_stopped": None,
    }


def _first_backend_row(status: str, *, generation: int = 1, detail: str | None = None) -> Roll:
    """The answer of a roll that names ``backend-1`` by a row and found the others restarted already."""
    roll = _all_skipped()
    roll["skipped"].remove("backend-1")
    roll["recycle"].insert(0, _row("backend-1", status, generation=generation, detail=detail))
    return roll


def _deferred_to(change: str) -> Roll:
    detail = f"its exit is deferred to its own in-flight change: {change}"
    return _first_backend_row("self-deferred", detail=detail)


def _changed(change: Callable[[Roll], object]) -> Roll:
    """The answer of :func:`_all_skipped` after ``change``."""
    roll = _all_skipped()
    change(roll)
    return roll


@pytest.mark.parametrize(
    "roll",
    [
        pytest.param(_all_skipped(), id="every-backend-skipped"),
        pytest.param(_first_backend_row("recycled"), id="recycled"),
        pytest.param(_deferred_to("the deployment keys of backend-1"), id="deferred-to-its-own-join"),
    ],
)
def test_an_answer_that_names_every_restart_is_accepted(roll: Roll) -> None:
    assert_roll_restarted_fleet(roll, _KEY, _BACKENDS, _SERVES)


@pytest.mark.parametrize(
    "roll",
    [
        pytest.param(None, id="no-roll"),
        pytest.param(
            _changed(lambda roll: roll.update(recycle_stopped={"kind": "backend", "name": None, "detail": "bus"})),
            id="stopped",
        ),
        pytest.param(_changed(lambda roll: roll["recycle"][0].update(keys=["OTHER_KEY"])), id="another-key"),
        pytest.param(_changed(lambda roll: roll["skipped"].remove("backend-2")), id="backend-left-out"),
        pytest.param(
            _changed(lambda roll: roll["recycle"].append(_row("backend-2", "recycled"))), id="backend-named-twice"
        ),
        pytest.param(_first_backend_row("recycled", generation=2), id="recycled-from-a-later-life"),
        pytest.param(_first_backend_row("timed-out"), id="timed-out"),
        pytest.param(_deferred_to("a config write"), id="deferred-to-another-change"),
        pytest.param(_changed(lambda roll: roll["fresh"].pop()), id="skipped-with-no-fresh-life"),
        pytest.param(_changed(lambda roll: roll["fresh"][0].update(generation=1)), id="skipped-at-its-old-life"),
        pytest.param(_changed(lambda roll: roll["recycle"].clear()), id="no-writer-row"),
        pytest.param(_changed(lambda roll: roll["recycle"][0].update(status="recycled")), id="writer-not-deferred"),
        pytest.param(
            _changed(lambda roll: roll["recycle"][0].update(generation_before=2)), id="writer-at-a-later-life"
        ),
    ],
)
def test_an_answer_that_misses_a_restart_is_refused(roll: Roll | None) -> None:
    with pytest.raises(AssertionError):
        assert_roll_restarted_fleet(roll, _KEY, _BACKENDS, _SERVES)


def test_a_fleet_with_no_backend_before_the_change_is_refused() -> None:
    with pytest.raises(AssertionError, match="no backend life before the change"):
        assert_roll_restarted_fleet(_changed(lambda roll: roll["skipped"].clear()), _KEY, {}, _SERVES)
