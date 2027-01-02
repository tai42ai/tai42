"""Every per-generation global stages, commits and aborts in lockstep through ``registry_staging``.

Each global is swapped for a fresh instance of its kit primitive, or emptied, so the test owns its state.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import pytest
from tai42_kit.access_control import registry as identity_registry
from tai42_kit.accounts import registry as accounts_registry
from tai42_kit.backend import stored_schedules
from tai42_kit.registry import NamedFactoryRegistry, StagedGeneration, StagedSlot

from tai42_skeleton.app import registry_staging
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.connectors import connect_ask_steps, connection_steps
from tai42_skeleton.connectors.providers import registry as connector_registry
from tai42_skeleton.monitoring import NoOpReader, NoOpWriter
from tai42_skeleton.monitoring import registry as monitoring_registry
from tai42_skeleton.operations.registry import operation_registry
from tai42_skeleton.plugins import registry as studio_registry
from tai42_skeleton.publications import kinds as page_kinds


class _MarkedMonitoring:
    """A monitoring backend carrying its marker; promoting it activates its (non-recording) writer."""

    def __init__(self, marker: str) -> None:
        self.marker = marker
        self.writer = NoOpWriter()
        self.reader = NoOpReader()


@pytest.fixture
def globals_(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    # A module that hands out its generation's own staging acts keeps that generation, emptied for the test.
    kept: dict[str, Any] = {
        "connector": connector_registry._GENERATION,
        "connect_ask": connect_ask_steps._GENERATION,
        "connection_steps": connection_steps._GENERATION,
        "page_kinds": page_kinds._GENERATION,
    }
    fresh: dict[str, Any] = {
        **kept,
        "schedule_store": StagedGeneration(stored_schedules._StoreSlot),
        "identity": NamedFactoryRegistry("Identity provider"),
        "accounts": NamedFactoryRegistry("Accounts provider"),
        "operation": StagedGeneration(dict),
        "routes": StagedGeneration(list),
        "monitoring": StagedSlot(),
        "studio": StagedSlot(),
    }
    monkeypatch.setattr(stored_schedules, "_STORE", fresh["schedule_store"])
    monkeypatch.setattr(identity_registry, "_PROVIDERS", fresh["identity"])
    monkeypatch.setattr(accounts_registry, "_PROVIDERS", fresh["accounts"])
    monkeypatch.setattr(operation_registry, "_generation", fresh["operation"])
    monkeypatch.setattr(route_registry, "_generation", fresh["routes"])
    monkeypatch.setattr(monitoring_registry, "_BACKEND", fresh["monitoring"])
    monkeypatch.setattr(studio_registry, "_REGISTRY", fresh["studio"])
    with contextlib.ExitStack() as emptied:
        for generation in kept.values():
            emptied.enter_context(generation.fresh())
        yield fresh


def _write(fresh: dict[str, Any], marker: str) -> None:
    fresh["connector"].write_target()["c"] = marker
    fresh["connect_ask"].write_target().append(marker)
    fresh["connection_steps"].write_target()["c"] = marker
    fresh["page_kinds"].write_target()["p"] = marker
    fresh["schedule_store"].write_target().registered = marker
    fresh["identity"].register("i", lambda: marker)
    fresh["accounts"].register("a", lambda: marker)
    fresh["operation"].write_target()["o"] = marker
    fresh["routes"].write_target().append(marker)
    fresh["monitoring"].set(_MarkedMonitoring(marker))
    fresh["studio"].set(marker)


def _committed(fresh: dict[str, Any]) -> dict[str, Any]:
    return {
        "connector": dict(fresh["connector"].committed()),
        "connect_ask": list(fresh["connect_ask"].committed()),
        "connection_steps": dict(fresh["connection_steps"].committed()),
        "page_kinds": dict(fresh["page_kinds"].committed()),
        "schedule_store": fresh["schedule_store"].committed().registered,
        "identity": [name for name, _ in fresh["identity"].items()],
        "accounts": [name for name, _ in fresh["accounts"].items()],
        "operation": dict(fresh["operation"].committed()),
        "routes": list(fresh["routes"].committed()),
        "monitoring": fresh["monitoring"].current().marker,
        "studio": fresh["studio"].current(),
    }


def _staging(fresh: dict[str, Any]) -> set[str]:
    generations = (
        "connector",
        "connect_ask",
        "connection_steps",
        "page_kinds",
        "schedule_store",
        "operation",
        "routes",
    )
    open_ = {name for name in generations if fresh[name].staging}
    open_ |= {name for name in ("identity", "accounts") if fresh[name]._generation.staging}
    open_ |= {name for name in ("monitoring", "studio") if fresh[name]._staging}
    return open_


def test_begin_opens_every_generation_and_abort_drops_them_all(globals_: dict[str, Any]) -> None:
    _write(globals_, "live")
    before = _committed(globals_)
    registry_staging.begin_staging_all()
    assert _staging(globals_) == set(globals_)
    _write(globals_, "next")
    assert _committed(globals_) == before
    registry_staging.abort_staging_all()
    assert _staging(globals_) == set()
    assert _committed(globals_) == before


def test_commit_promotes_every_staged_generation(globals_: dict[str, Any]) -> None:
    _write(globals_, "live")
    registry_staging.begin_staging_all()
    _write(globals_, "next")
    registry_staging.commit_staging_all()
    assert _staging(globals_) == set()
    after = _committed(globals_)
    assert after["connector"] == {"c": "next"}
    assert after["connect_ask"] == ["next"]
    assert after["connection_steps"] == {"c": "next"}
    assert after["page_kinds"] == {"p": "next"}
    assert after["schedule_store"] == "next"
    assert after["operation"] == {"o": "next"}
    assert after["routes"] == ["next"]
    assert after["monitoring"] == "next"
    assert after["studio"] == "next"
