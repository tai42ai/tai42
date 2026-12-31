"""A config the server cannot start with is refused by every write door, nothing written and nothing broadcast.

Each door hands the config it is about to store to this process's epoch build and persists only
once that build succeeded; a build refused and discarded is raised as
:class:`~tai42_skeleton.config.errors.UnstartableConfigError` in the build's words.
"""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tai42_skeleton.app import instance
from tai42_skeleton.app.discarded_build import is_discarded_build_failure
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.operations.backup import import_backup

from .._fakes.bus import FakeBus
from .._worker_bus import enable_bus
from .fake_pipeline import FakeConfigStore, FakeReloadAdmin, _service, discarded_build_failure

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_STORED_MANIFEST = {"mcp": [{"title": "old", "config": {"url": "http://old"}}]}
_STORED_ENV = {"KEPT": "1", "CHANGED": "before"}
_ADDED = {"title": "new", "config": {"url": "http://new"}}
_CAUSE = "tools plugin 'pkg.absent' failed to import"
_REFUSAL = f"the server cannot start with this config: {_CAUSE}"


def _add(document: dict[str, Any]) -> None:
    document["mcp"] = [*document["mcp"], copy.deepcopy(_ADDED)]


async def _prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
    return {"CHANGED": "after"}, _add


async def _no_previous(_env: dict[str, str]) -> None:
    return None


_MANIFEST_AFTER = {"mcp": [*_STORED_MANIFEST["mcp"], _ADDED]}
_ENV_AFTER = {"KEPT": "1", "CHANGED": "after"}

# Each door's call, with the manifest and the env it leaves stored.
_DOORS: dict[str, tuple[Callable[[ConfigService], Awaitable[object]], dict[str, Any], dict[str, str]]] = {
    "apply_change": (lambda service: service.apply_change(_add), _MANIFEST_AFTER, _STORED_ENV),
    "persist_change": (lambda service: service.persist_change(_add), _MANIFEST_AFTER, _STORED_ENV),
    "apply_replace": (
        lambda service: service.apply_replace({"mcp": [copy.deepcopy(_ADDED)]}),
        {"mcp": [_ADDED]},
        _STORED_ENV,
    ),
    "apply_env_change": (
        lambda service: service.apply_env_change({"CHANGED": "after"}),
        _STORED_MANIFEST,
        _ENV_AFTER,
    ),
    "apply_derived_env_change": (
        lambda service: service.apply_derived_env_change(lambda _stored: {"CHANGED": "after"}),
        _STORED_MANIFEST,
        _ENV_AFTER,
    ),
    "apply_env_and_change": (lambda service: service.apply_env_and_change(_prepare), _MANIFEST_AFTER, _ENV_AFTER),
    "apply_replace_env": (
        lambda service: service.apply_replace_env(dict(_ENV_AFTER), save_previous=_no_previous),
        _STORED_MANIFEST,
        _ENV_AFTER,
    ),
}


def _store() -> FakeConfigStore:
    return FakeConfigStore(manifest=copy.deepcopy(_STORED_MANIFEST), env=dict(_STORED_ENV))


def _assert_untouched(store: FakeConfigStore) -> None:
    assert store.manifest == _STORED_MANIFEST
    assert store.env == _STORED_ENV
    assert store.persisted == []
    assert store.env_writes == []


@pytest.mark.parametrize("door", _DOORS)
async def test_a_write_the_server_cannot_start_with_is_refused_with_nothing_persisted(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    enable_bus(monkeypatch)
    store = _store()
    failure = await discarded_build_failure(RuntimeError(_CAUSE))
    service, admin, bus = _service(store, admin=FakeReloadAdmin(raise_reload=failure))

    with pytest.raises(UnstartableConfigError) as refused:
        await _DOORS[door][0](service)

    assert str(refused.value) == _REFUSAL
    assert refused.value.__cause__ is failure
    _assert_untouched(store)
    assert admin.calls == 1
    assert bus.publish_calls == []


@pytest.mark.parametrize("door", _DOORS)
async def test_a_write_builds_the_config_it_leaves_before_it_persists(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    enable_bus(monkeypatch)
    store = _store()
    write, manifest_after, env_after = _DOORS[door]
    service, admin, _bus = _service(store, admin=FakeReloadAdmin(during_reload=lambda: _assert_untouched(store)))

    await write(service)

    assert admin.calls == 1
    assert admin.last_env == env_after
    assert admin.last_manifest is not None
    assert [entry.title for entry in admin.last_manifest.mcp] == [entry["title"] for entry in manifest_after["mcp"]]
    assert (store.manifest, store.env) == (manifest_after, env_after)


async def test_an_env_write_over_a_store_with_no_manifest_raises_the_missing_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store = _store()

    def no_manifest() -> dict[str, Any]:
        raise FileNotFoundError("Manifest not found: manifest.yml")

    monkeypatch.setattr(store, "read_manifest_preserved", no_manifest)
    service, _admin, bus = _service(store)

    with pytest.raises(FileNotFoundError, match="Manifest not found"):
        await service.apply_env_change({"CHANGED": "after"})

    assert store.env_writes == []
    assert bus.publish_calls == []


@pytest.mark.parametrize(
    ("section", "payload"), [("manifest", {"mcp": [copy.deepcopy(_ADDED)]}), ("env", {"CHANGED": "after"})]
)
async def test_a_backup_section_the_server_cannot_start_with_is_refused_with_nothing_restored(
    monkeypatch: pytest.MonkeyPatch, section: str, payload: dict[str, Any]
) -> None:
    from tai42_contract.app import tai42_app

    enable_bus(monkeypatch)
    store = _store()
    failure = await discarded_build_failure(RuntimeError(_CAUSE))
    assert is_discarded_build_failure(failure)
    service, _admin, _bus = _service(store, admin=FakeReloadAdmin(raise_reload=failure))
    monkeypatch.setattr(ConfigService, "from_app", classmethod(lambda cls: service))
    app = instance.build_app()
    monkeypatch.setattr(app, "_config_manager", store)
    monkeypatch.setattr(app, "_bus", FakeBus())

    with tai42_app.bound(app):
        reports = await import_backup({"version": 1, "sections": {section: payload}}, [section])

    report = reports.sections[section]
    assert report.errors == [_REFUSAL]
    assert (report.created, report.updated) == (0, 0)
    _assert_untouched(store)
