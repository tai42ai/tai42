"""A config the server cannot start with is refused by every write door, nothing written and nothing broadcast.

Each door hands the config it is about to store to this process's epoch build and persists only
once that build succeeded; a build refused and discarded is raised as
:class:`~tai42_skeleton.config.errors.UnstartableConfigError` in the words the build's failure holds
for the caller, or under an ``error_id`` where it holds none. The store call runs between the build
and its swap: one that raises discards the build.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_kit.settings import NotConfiguredError
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.access_control.errors import AccessControlStartError
from tai42_skeleton.app.build import build_app
from tai42_skeleton.app.discarded_build import is_discarded_build_failure
from tai42_skeleton.app.lifecycle.errors import LifecycleHandlersError
from tai42_skeleton.app.mount_map import MountMapError
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.operations._broadcast import FleetBroadcastError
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
    failure = await discarded_build_failure(CorePluginBootError(_CAUSE))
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


@pytest.mark.parametrize("door", _DOORS)
async def test_a_write_the_store_refuses_discards_its_build_and_is_raised_as_the_stores_error(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    enable_bus(monkeypatch)
    store = _store()
    refused = OSError(16, "Device or resource busy")

    def _refuse(*_args: object) -> None:
        raise refused

    for write in ("mutate_manifest", "replace_manifest", "write_env", "replace_env"):
        monkeypatch.setattr(store, write, _refuse)
    service, admin, bus = _service(store)

    with pytest.raises(OSError, match="Device or resource busy") as raised:
        await _DOORS[door][0](service)

    assert raised.value is refused
    assert admin.steps == ["build", "persist", "discard"]
    assert bus.publish_calls == []
    _assert_untouched(store)


@pytest.mark.parametrize("door", _DOORS)
async def test_a_write_is_stored_and_its_exclusion_released_before_the_previous_generation_retires(
    monkeypatch: pytest.MonkeyPatch, door: str
) -> None:
    enable_bus(monkeypatch)
    store = _store()
    write, manifest_after, env_after = _DOORS[door]
    at_retire: list[tuple[dict[str, Any], dict[str, str]]] = []

    async def _another_writer() -> None:
        async with asyncio.timeout(WAIT_TIMEOUT_S), service._write_exclusion():
            at_retire.append((copy.deepcopy(store.manifest), dict(store.env)))

    service, admin, bus = _service(store, admin=FakeReloadAdmin(during_retire=_another_writer))

    await write(service)

    assert admin.steps == ["build", "persist", "swap", "release", "retire"]
    assert at_retire == [(manifest_after, env_after)]
    assert len(bus.publish_calls) == (0 if door == "persist_change" else 1)


async def test_a_failure_after_the_write_is_stored_is_broadcast_and_raised_with_its_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store = _store()
    failure = LifecycleHandlersError([("reload_warmers", RuntimeError("warm-up failed"))])
    service, _admin, bus = _service(store, admin=FakeReloadAdmin(raise_retire=failure))

    with pytest.raises(FleetBroadcastError) as raised:
        await service.apply_env_change({"CHANGED": "after"})

    assert raised.value.__cause__ is failure
    assert store.env == _ENV_AFTER
    assert len(bus.publish_calls) == 1
    assert raised.value.local is not None
    assert raised.value.local.outcome == "failed"


@pytest.mark.parametrize(
    "failure",
    [
        LifecycleHandlersError([("probe", AccessControlStartError("identity provider 'sample' is not loaded"))]),
        TaiValidationError("Tools 'sample' not found in server."),
        MountMapError("a public route may not mount there"),
    ],
    ids=["handler", "tool", "mount"],
)
async def test_a_refusal_the_start_wrote_is_told_whole(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    enable_bus(monkeypatch)
    raised = await discarded_build_failure(failure)
    service, _admin, _bus = _service(_store(), admin=FakeReloadAdmin(raise_reload=raised))

    with pytest.raises(UnstartableConfigError) as refused:
        await service.apply_env_change({"CHANGED": "after"})

    written = failure.errors[0][1] if isinstance(failure, LifecycleHandlersError) else failure
    assert str(refused.value) == f"the server cannot start with this config: {written}"


async def test_a_setting_a_lifecycle_handler_misses_is_named_and_nothing_else_of_its_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    failure = await discarded_build_failure(
        LifecycleHandlersError(
            [
                ("open_store", ConnectionError("cannot reach store.internal:6379")),
                ("open_sample", NotConfiguredError("SAMPLE_URL is not set")),
            ]
        )
    )
    service, _admin, _bus = _service(_store(), admin=FakeReloadAdmin(raise_reload=failure))

    with pytest.raises(UnstartableConfigError) as refused:
        await service.apply_env_change({"CHANGED": "after"})

    assert str(refused.value) == "the server cannot start with this config: SAMPLE_URL is not set"


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("cannot reach store.internal:5432"),
        LifecycleHandlersError([("open_store", ConnectionError("cannot reach store.internal:6379"))]),
        RuntimeError("a fault nothing foresaw"),
        KeyError("sample"),
    ],
    ids=["store", "handler", "untyped", "lookup"],
)
async def test_a_failure_not_written_for_the_caller_is_logged_whole_and_answered_by_its_id(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: Exception
) -> None:
    enable_bus(monkeypatch)
    raised = await discarded_build_failure(failure)
    service, _admin, _bus = _service(_store(), admin=FakeReloadAdmin(raise_reload=raised))

    with caplog.at_level(logging.ERROR), pytest.raises(UnstartableConfigError) as refused:
        await service.apply_env_change({"CHANGED": "after"})

    answered = re.fullmatch(
        r"the server cannot start with this config: a step of the start failed; "
        r"the server log says why \(error_id ([0-9a-f]{32})\)",
        str(refused.value),
    )
    assert answered is not None
    logged = [record for record in caplog.records if answered[1] in record.getMessage()]
    assert len(logged) == 1
    assert logged[0].exc_info is not None
    assert logged[0].exc_info[1] is raised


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
    failure = await discarded_build_failure(CorePluginBootError(_CAUSE))
    assert is_discarded_build_failure(failure)
    service, _admin, _bus = _service(store, admin=FakeReloadAdmin(raise_reload=failure))
    monkeypatch.setattr(ConfigService, "from_app", classmethod(lambda cls: service))
    app = build_app()
    monkeypatch.setattr(app, "_config_manager", store)
    monkeypatch.setattr(app, "_bus", FakeBus())

    with tai42_app.bound(app):
        reports = await import_backup({"version": 1, "sections": {section: payload}}, [section])

    report = reports.sections[section]
    assert report.errors == [_REFUSAL]
    assert (report.created, report.updated) == (0, 0)
    _assert_untouched(store)
