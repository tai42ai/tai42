"""A setting's write naming a stored file is refused unless the file is shared with everyone.

Every env write of :class:`~tai42_skeleton.config.service.ConfigService` is read: the settings
page's save and the restore (``apply_env_change``), the install (``apply_env_and_change``) and a
profile's apply (``apply_replace_env``). The check is change-aware on the file named: a write
that carries a setting naming the file it names now is not refused.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.manifest import Manifest

from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .._fakes.templated_setting import OTHER_PROMPT_ENV, PROMPT_ENV, register_prompted_settings
from .._helpers import recapture_deployment_env
from .fake_pipeline import (
    FakeConfigStore,
    _no_bus,
    _reset_settings_after,  # noqa: F401  — autouse fixture, active on import
    _service,
)

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_PRIVATE = json.dumps({"id": "x/private"})
_NAMED = json.dumps({"id": "x/named"})
_EVERYONE = json.dumps({"id": "x/everyone"})


def _refusal(env_var: str, resource_id: str) -> str:
    return f"setting {env_var} names file {resource_id}, which is not shared with everyone"


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    _no_bus(monkeypatch)
    register_prompted_settings(monkeypatch)
    with tai42_app.bound(instance.build_app()):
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


async def test_a_save_carrying_the_file_the_setting_names_now_is_written_after_the_maker_s_unshare(
    files: MemoryStoredFileOwnership,
) -> None:
    # The setting was admitted while the file was shared with everyone; the maker's later
    # unshare leaves it standing, and a read-modify-write round-trip re-sends it.
    store = FakeConfigStore(manifest={"mcp": []}, env={PROMPT_ENV: _PRIVATE})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({PROMPT_ENV: _PRIVATE, "OTHER_KEY": "v"})
    await service.apply_env_change({"THIRD_KEY": "w"})

    assert store.env == {PROMPT_ENV: _PRIVATE, "OTHER_KEY": "v", "THIRD_KEY": "w"}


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


async def test_a_profile_apply_carrying_the_stored_setting_unchanged_is_applied(
    files: MemoryStoredFileOwnership,
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={PROMPT_ENV: _PRIVATE})
    service, _admin, _bus = _service(store)

    await service.apply_replace_env(
        {PROMPT_ENV: _PRIVATE, "NEW_KEY": "v"}, save_previous=_no_previous, build_and_swap=_no_swap
    )

    assert store.env == {PROMPT_ENV: _PRIVATE, "NEW_KEY": "v"}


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
    register_prompted_settings(monkeypatch)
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
