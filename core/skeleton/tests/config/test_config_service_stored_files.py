"""A setting's write naming a stored file is refused unless the file is shared with everyone.

Every env write of :class:`~tai42_skeleton.config.service.ConfigService` is read: the settings
page's save and the restore (``apply_env_change``), the install (``apply_env_and_change``) and a
profile's apply (``apply_replace_env``). The check is change-aware on the file named: a write
beside a setting the deployment sets, naming a file not shared with everyone, is not refused.
The files a write newly names are held from the check through the env's persist: a lowering of
one waits for the persist and is then refused, the setting stored; a lowering that landed first
refuses the write.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import instance
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import ConflictError

from .._deployment_env import recapture_deployment_env
from .._fakes.caller_reach import bound_caller
from .._fakes.configuration_race import Pause, lower_to_private, race_lowering
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import HeldMemoryRecords, MemoryStoredFileOwnership, install_over_staged_records
from .._fakes.stored_settings import serve_stored_settings
from .._fakes.templated_setting import OTHER_PROMPT_ENV, PROMPT_ENV, prompted_settings_registered
from .._worker_bus import disable_bus
from .fake_pipeline import FakeConfigStore, _service

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_PRIVATE = json.dumps({"id": "x/private"})
_NAMED = json.dumps({"id": "x/named"})
_EVERYONE = json.dumps({"id": "x/everyone"})


def _refusal(env_var: str, resource_id: str) -> str:
    return f"setting {env_var} names file {resource_id}, which is not shared with everyone"


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    disable_bus(monkeypatch)
    with prompted_settings_registered(), tai42_app.bound(instance.build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/private", ".", owner="x")
        stage_stored_file(records, "x/named", ".", owner="x", visibility="shared", shared_with=["q"])
        stage_stored_file(records, "x/everyone", ".", owner="x", visibility="shared", shared_with="*")
        yield records


# -- the settings page's save and the restore (apply_env_change) --------------------------------


@pytest.mark.parametrize(("value", "resource_id"), [(_PRIVATE, "x/private"), (_NAMED, "x/named")])
async def test_a_save_naming_a_file_not_shared_with_everyone_is_refused_and_writes_nothing(
    files: MemoryStoredFileOwnership, value: str, resource_id: str
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match="not shared with everyone") as refused:
        await service.apply_env_change({PROMPT_ENV: value, "OTHER_KEY": "v"})

    assert str(refused.value) == _refusal(PROMPT_ENV, resource_id)
    assert store.env_writes == []
    assert admin.calls == 0


async def test_a_save_naming_a_file_shared_with_everyone_is_written(files: MemoryStoredFileOwnership) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({PROMPT_ENV: _EVERYONE})

    assert store.env == {PROMPT_ENV: _EVERYONE}


async def test_every_setting_naming_such_a_file_is_named_in_one_refusal(files: MemoryStoredFileOwnership) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match="not shared with everyone") as refused:
        await service.apply_env_change({PROMPT_ENV: _PRIVATE, OTHER_PROMPT_ENV: _NAMED})

    assert str(refused.value) == f"{_refusal(PROMPT_ENV, 'x/private')}\n{_refusal(OTHER_PROMPT_ENV, 'x/named')}"
    assert store.env_writes == []


async def test_a_derived_change_is_read_as_the_save_is(files: MemoryStoredFileOwnership) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_refusal(PROMPT_ENV, "x/private")):
        await service.apply_derived_env_change(lambda _stored: {PROMPT_ENV: _PRIVATE})

    assert store.env_writes == []


# -- the install (apply_env_and_change) ---------------------------------------------------------


def _prepare(
    changes: dict[str, str],
) -> Callable[[dict[str, str]], Awaitable[tuple[dict[str, str], Callable[[dict[str, Any]], None]]]]:
    def mutator(document: dict[str, Any]) -> None:
        document["mcp"] = []

    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return changes, mutator

    return prepare


async def test_an_install_naming_a_private_file_is_refused_before_the_env_and_the_manifest_are_written(
    files: MemoryStoredFileOwnership,
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match="not shared with everyone") as refused:
        await service.apply_env_and_change(_prepare({PROMPT_ENV: _PRIVATE}))

    assert str(refused.value) == _refusal(PROMPT_ENV, "x/private")
    assert store.env_writes == []
    assert store.persisted == []
    assert admin.calls == 0


async def test_an_install_naming_a_file_shared_with_everyone_is_written(files: MemoryStoredFileOwnership) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    await service.apply_env_and_change(_prepare({PROMPT_ENV: _EVERYONE}))

    assert store.env == {PROMPT_ENV: _EVERYONE}
    assert len(store.persisted) == 1


# -- a profile's apply (apply_replace_env) ------------------------------------------------------


async def _no_previous(_stored: dict[str, str]) -> None:
    return None


async def _no_swap(_env: dict[str, str], *, ownership: DeploymentOwnership) -> Epoch:
    return Epoch(number=0)


async def test_a_profile_apply_naming_a_private_file_is_refused_and_replaces_nothing(
    files: MemoryStoredFileOwnership,
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={"KEPT": "1"})
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match="not shared with everyone") as refused:
        await service.apply_replace_env({PROMPT_ENV: _PRIVATE}, save_previous=_no_previous, build_and_swap=_no_swap)

    assert str(refused.value) == _refusal(PROMPT_ENV, "x/private")
    assert store.env == {"KEPT": "1"}
    assert store.env_writes == []


async def test_a_profile_apply_naming_a_file_shared_with_everyone_is_applied(
    files: MemoryStoredFileOwnership,
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    await service.apply_replace_env({PROMPT_ENV: _EVERYONE}, save_previous=_no_previous, build_and_swap=_no_swap)

    assert store.env == {PROMPT_ENV: _EVERYONE}


# -- the deployment's own env -------------------------------------------------------------------


async def test_a_save_beside_a_setting_the_deployment_sets_to_a_private_file_is_written(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    monkeypatch.setenv(PROMPT_ENV, _PRIVATE)
    recapture_deployment_env()
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({"OTHER_KEY": "v"})

    assert store.env == {"OTHER_KEY": "v"}


async def test_a_deployment_s_start_with_a_setting_naming_a_private_file_is_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with prompted_settings_registered():
        monkeypatch.setenv(PROMPT_ENV, _PRIVATE)
        recapture_deployment_env()

        async with instance.app.app_context(Manifest.model_validate({"mcp": []})):
            assert os.environ[PROMPT_ENV] == _PRIVATE


_MALFORMED = "hello"


async def test_a_save_of_another_key_beside_a_deployment_setting_that_is_no_templated_text_is_written(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    monkeypatch.setenv(PROMPT_ENV, _MALFORMED)
    recapture_deployment_env()
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({"OTHER_KEY": "v"})

    assert store.env == {"OTHER_KEY": "v"}


async def test_a_profile_apply_beside_a_deployment_setting_that_is_no_templated_text_is_applied(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership
) -> None:
    monkeypatch.setenv(PROMPT_ENV, _MALFORMED)
    recapture_deployment_env()
    store = FakeConfigStore(manifest={"mcp": []}, env={"KEPT": "1"})
    service, _admin, _bus = _service(store)

    await service.apply_replace_env({"NEW_KEY": "v"}, save_previous=_no_previous, build_and_swap=_no_swap)

    assert store.env == {"NEW_KEY": "v"}


async def test_a_save_setting_a_value_that_is_no_templated_text_is_refused_naming_the_setting(
    files: MemoryStoredFileOwnership,
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match=f"^setting {PROMPT_ENV} is not a templated text: "):
        await service.apply_env_change({PROMPT_ENV: _MALFORMED})

    assert store.env_writes == []
    assert admin.calls == 0


async def test_a_save_setting_a_malformed_templated_text_is_refused_naming_the_rule_never_the_value(
    files: MemoryStoredFileOwnership,
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, admin, _bus = _service(store)

    refusal = f"setting {PROMPT_ENV} is not a templated text: content: Input should be a valid string"
    with pytest.raises(ValueError, match=f"^{re.escape(refusal)}$"):
        await service.apply_env_change({PROMPT_ENV: '{"content": 7, "kwargs": {"token": "s3cr3t"}}'})

    assert store.env_writes == []
    assert admin.calls == 0


# -- the write and a lowering of a file it names, raced -----------------------------------------

_UNSHARE_REFUSED = "file x/everyone cannot be unshared — held by:"

_DOORS = pytest.mark.parametrize(
    ("door", "after_persist"),
    [
        (lambda service: service.apply_env_change({PROMPT_ENV: _EVERYONE}), "_reload_and_broadcast"),
        (lambda service: service.apply_env_and_change(_prepare({PROMPT_ENV: _EVERYONE})), "_reload_and_broadcast"),
        (
            lambda service: service.apply_replace_env(
                {PROMPT_ENV: _EVERYONE}, save_previous=_no_previous, build_and_swap=_no_swap
            ),
            "_broadcast_profile_reload",
        ),
    ],
    ids=["save", "install", "profile"],
)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> Iterator[FakeConfigStore]:
    """An empty store whose config service is the app's, an administrator acting."""
    store = serve_stored_settings(monkeypatch)
    with bound_caller(monkeypatch, admin=True):
        yield store


def _pause_at_revalidation(monkeypatch: pytest.MonkeyPatch, service: ConfigService) -> Pause:
    pause = Pause()
    revalidate = service._validate_again_if_moved

    async def paused(*args: Any, **kwargs: Any) -> Any:
        await pause()
        return await revalidate(*args, **kwargs)

    monkeypatch.setattr(service, "_validate_again_if_moved", paused)
    return pause


@_DOORS
async def test_a_lowering_raced_against_the_write_waits_for_its_persist_and_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    service = ConfigService.from_app()
    pause = _pause_at_revalidation(monkeypatch, service)

    race = await race_lowering(door(service), pause, lambda: lower_to_private("x/everyone"))

    assert race.lowering_waited
    assert isinstance(race.lowered, ConflictError)
    assert str(race.lowered).startswith(_UNSHARE_REFUSED)
    assert served.env[PROMPT_ENV] == _EVERYONE
    assert files.records["x/everyone"].shared_with == "*"


@_DOORS
async def test_a_write_after_the_lowering_landed_is_refused_and_writes_nothing(
    files: MemoryStoredFileOwnership,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    await lower_to_private("x/everyone")

    with pytest.raises(ValueError, match="not shared with everyone") as refused:
        await door(ConfigService.from_app())

    assert str(refused.value) == _refusal(PROMPT_ENV, "x/everyone")
    assert served.env_writes == []


@_DOORS
async def test_the_hold_ends_at_the_persist_and_a_lowering_before_the_reload_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    service = ConfigService.from_app()
    converge = getattr(service, after_persist)
    lowered: list[BaseException | None] = []

    async def lowering_first(*args: Any, **kwargs: Any) -> Any:
        lowered.extend(
            await asyncio.gather(
                asyncio.wait_for(lower_to_private("x/everyone"), WAIT_TIMEOUT_S), return_exceptions=True
            )
        )
        return await converge(*args, **kwargs)

    monkeypatch.setattr(service, after_persist, lowering_first)

    await door(service)

    assert os.environ.get(PROMPT_ENV) is None
    assert len(lowered) == 1
    assert isinstance(lowered[0], ConflictError)
    assert str(lowered[0]).startswith(_UNSHARE_REFUSED)
    assert files.records["x/everyone"].shared_with == "*"


@_DOORS
async def test_a_persist_that_raises_lands_nothing_and_releases_the_files(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    def refuse(_config: dict[str, str]) -> None:
        raise OSError("the env store is read-only")

    monkeypatch.setattr(served, "write_env", refuse)
    monkeypatch.setattr(served, "replace_env", refuse)

    with pytest.raises(OSError, match="read-only"):
        await door(ConfigService.from_app())

    assert served.env == {}
    await asyncio.wait_for(lower_to_private("x/everyone"), WAIT_TIMEOUT_S)
    assert files.records["x/everyone"].shared_with is None


async def test_a_setting_the_store_holds_and_the_process_has_not_applied_holds_the_file(
    files: MemoryStoredFileOwnership, served: FakeConfigStore
) -> None:
    served.env[PROMPT_ENV] = _EVERYONE

    with pytest.raises(ConflictError) as refused:
        await lower_to_private("x/everyone")

    assert os.environ.get(PROMPT_ENV) is None
    assert str(refused.value).startswith(_UNSHARE_REFUSED)
    assert files.records["x/everyone"].shared_with == "*"


# -- the records hold's release, after the persist ----------------------------------------------

_EXCLUSION_LOGGER = "tai42_skeleton.config.service.exclusion"
_RELEASE_ERROR = "the stored files' records hold: ConnectionError: the records connection was lost at its commit"


class _ReleaseFails(MemoryStoredFileOwnership):
    """The records, whose hold's exit — its connection's commit — raises on every exit of its block."""

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldMemoryRecords]:
        try:
            async with super().held(resource_ids) as held:
                yield held
        finally:
            raise ConnectionError("the records connection was lost at its commit")


@pytest.fixture
def release_fails(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> _ReleaseFails:
    return install_over_staged_records(monkeypatch, _ReleaseFails(), files)


@_DOORS
async def test_a_hold_whose_release_raises_after_the_persist_is_logged_and_reported_and_the_reload_runs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    release_fails: _ReleaseFails,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    service = ConfigService.from_app()
    converge = getattr(service, after_persist)
    converged: list[bool] = []

    async def converging(*args: Any, **kwargs: Any) -> Any:
        converged.append(True)
        return await converge(*args, **kwargs)

    monkeypatch.setattr(service, after_persist, converging)

    with caplog.at_level(logging.ERROR, logger=_EXCLUSION_LOGGER):
        result = await door(service)

    assert served.env[PROMPT_ENV] == _EVERYONE
    assert converged == [True]
    assert result.span_release_error == _RELEASE_ERROR
    (record,) = [record for record in caplog.records if record.name == _EXCLUSION_LOGGER]
    assert record.levelno == logging.ERROR
    assert "the write persisted and the change stands" in record.getMessage()
    assert not release_fails._locks["x/everyone"].locked()


@_DOORS
async def test_a_hold_whose_release_raises_after_the_persist_raised_raises_the_persist_s_error(
    monkeypatch: pytest.MonkeyPatch,
    release_fails: _ReleaseFails,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    def refuse(_config: dict[str, str]) -> None:
        raise OSError("the env store is read-only")

    monkeypatch.setattr(served, "write_env", refuse)
    monkeypatch.setattr(served, "replace_env", refuse)

    with pytest.raises(OSError, match="read-only"):
        await door(ConfigService.from_app())

    assert served.env == {}


@_DOORS
async def test_a_hold_whose_release_raises_after_the_writer_was_cancelled_re_raises_the_cancellation(
    monkeypatch: pytest.MonkeyPatch,
    release_fails: _ReleaseFails,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    def cancelled(_config: dict[str, str]) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(served, "write_env", cancelled)
    monkeypatch.setattr(served, "replace_env", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await door(ConfigService.from_app())


_SPAN_RELEASE_ERROR = "the store's write span: OSError: releasing the span failed"


@_DOORS
async def test_a_span_whose_release_raises_after_the_persist_is_named_as_the_span_and_the_records_are_released(
    caplog: pytest.LogCaptureFixture,
    files: MemoryStoredFileOwnership,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    served.fail_exit = OSError("releasing the span failed")

    with caplog.at_level(logging.ERROR, logger=_EXCLUSION_LOGGER):
        result = await door(ConfigService.from_app())

    assert served.env[PROMPT_ENV] == _EVERYONE
    assert result.span_release_error == _SPAN_RELEASE_ERROR
    (record,) = [record for record in caplog.records if record.name == _EXCLUSION_LOGGER]
    assert "the store's write span" in record.getMessage()
    assert not files._locks["x/everyone"].locked()


@_DOORS
async def test_a_hold_and_a_span_whose_releases_both_raise_after_the_persist_are_each_named_in_release_order(
    caplog: pytest.LogCaptureFixture,
    release_fails: _ReleaseFails,
    served: FakeConfigStore,
    door: Callable[[ConfigService], Awaitable[Any]],
    after_persist: str,
) -> None:
    served.fail_exit = OSError("releasing the span failed")

    with caplog.at_level(logging.ERROR, logger=_EXCLUSION_LOGGER):
        result = await door(ConfigService.from_app())

    assert served.env[PROMPT_ENV] == _EVERYONE
    assert result.span_release_error == f"{_RELEASE_ERROR}; {_SPAN_RELEASE_ERROR}"
    records = [record.getMessage() for record in caplog.records if record.name == _EXCLUSION_LOGGER]
    assert len(records) == 2
    assert "the stored files' records hold" in records[0]
    assert "the store's write span" in records[1]
    assert not release_fails._locks["x/everyone"].locked()
