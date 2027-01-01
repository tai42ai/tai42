"""The answer a fleet recycle roll gives, checked against the worker lives that stood before the change."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def assert_roll_restarted_fleet(
    roll: Mapping[str, Any] | None, key: str, backends: Mapping[str, int], serves: Mapping[str, int]
) -> None:
    """The roll a serve worker ran over ``key`` ended with every backend restarted and its own exit owed.

    ``backends`` and ``serves`` are the lives before the change, ``{name: generation}``. A backend's
    first life may still run its deployment-keys join, and the new life of a restarted one runs its
    own; a join rolls every worker still reporting the key, so it may restart a backend before this
    roll reaches it. Each backend is therefore named once, in one of two places:

    * ``recycle``, from its old life: ``recycled``, or ``self-deferred`` when its own join holds its exit;
    * ``skipped``, its new life under ``fresh``: it was restarted already and confirmed the new value.

    The one other ``self-deferred`` row is the serve worker that ran the roll.
    """
    assert roll is not None, "the change ran no recycle roll"
    assert roll["recycle_stopped"] is None, f"the recycle roll stopped: {roll}"
    assert all(row["keys"] == [key] for row in roll["recycle"]), roll

    assert backends, "no backend life before the change"
    rows = [row for row in roll["recycle"] if row["kind"] == "backend"]
    assert sorted([*(row["name"] for row in rows), *roll["skipped"]]) == sorted(backends), (roll, backends)
    for row in rows:
        assert row["generation_before"] == backends[row["name"]], (row, backends)
        if row["status"] == "self-deferred":
            own_join = f"its exit is deferred to its own in-flight change: the deployment keys of {row['name']}"
            assert row["detail"].endswith(own_join), row
        else:
            assert row["status"] == "recycled", f"a backend row did not converge: {row} in {roll}"
    fresh = {life["name"]: life["generation"] for life in roll["fresh"]}
    for name in roll["skipped"]:
        assert fresh.get(name, 0) > backends[name], (name, roll, backends)

    writers = [row for row in roll["recycle"] if row["kind"] == "serve" and row["status"] == "self-deferred"]
    assert len(writers) == 1, f"expected exactly one self-deferred serve row: {roll}"
    assert writers[0]["generation_before"] == serves[writers[0]["name"]], (writers, serves)


__all__ = ["assert_roll_restarted_fleet"]
