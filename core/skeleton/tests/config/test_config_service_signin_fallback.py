"""A write of a loaded kind's sign-in fall-back setting: refused unless a credential of its item's connector.

Every env write of :class:`~tai42_skeleton.config.service.ConfigService` is read: the settings
page's save and the restore (``apply_env_change``), the install (``apply_env_and_change``, and
``apply_derived_env_change`` for its env-only step), a profile's save (``validate_profile_env``)
and its apply (``apply_replace_env``). The setting and its connector are read import-free from
the ``agent-kind`` items of the plugins the manifest as the write leaves it loads: a neutral
plugin laid out on an isolated ``sys.path``, whose kind module does not exist. The check is
change-aware: a value the stored env already holds is not read again.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.sessions import kind_registry

from .._worker_bus import disable_bus
from ..db import _chain_plugin as probe
from ..operations.sessions._kinds import SIGNIN_CONNECTOR, NeutralKind, kind_item
from .fake_pipeline import FakeConfigStore, _service

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_SETTING = "NEUTRAL_FALLBACK"
_KIND_MODULE = f"{probe.TOP_LEVEL}.kind"
_LOADING = {"mcp": [], "agents": [{"title": "signing", "module": _KIND_MODULE}]}
_VALID = json.dumps({"way": "form", "fields": {"token": "t-1"}})
_BARE = "t-1"
_REFUSAL = f"{_SETTING} must be an object {{way, fields}}"


def _signing_spec_text() -> str:
    """The packaged spec whose ``agent-kind`` item ships the sign-in connector and declares the fall-back setting."""
    return json.dumps(
        {
            "spec_version": 1,
            "namespace": "tai42",
            "name": "chainprobe",
            "package": probe.DIST,
            "version": "1.0.0",
            "description": "A neutral signing-kind test plugin",
            "license": "Apache-2.0",
            "contract": ">=0.1,<1000",
            "categories": ["dev"],
            "provides": [
                {
                    "kind": "agent-kind",
                    "name": "signing",
                    "module": _KIND_MODULE,
                    "description": "The signing kind.",
                    "connector": SIGNIN_CONNECTOR,
                    "signin_fallback_setting": _SETTING,
                }
            ],
        }
    )


@pytest.fixture(autouse=True)
def signing_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The plugin of the signing kind installed, no kind registered and no connector installed."""
    disable_bus(monkeypatch)
    kind_registry.reset_kind_registry()
    with probe.installed_on_sys_path(tmp_path / "site", monkeypatch, spec_text=_signing_spec_text()):
        yield
    assert _KIND_MODULE not in sys.modules


def _prepare(
    changes: dict[str, str],
) -> Callable[[dict[str, str]], Awaitable[tuple[dict[str, str], Callable[[dict[str, Any]], None]]]]:
    def mutator(document: dict[str, Any]) -> None:
        document["agents"] = list(_LOADING["agents"])

    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return changes, mutator

    return prepare


async def _no_previous(_stored: dict[str, str]) -> None:
    return None


async def _no_swap(_env: dict[str, str], *, ownership: DeploymentOwnership, **_: Any) -> Epoch:
    return Epoch(number=0)


async def test_a_save_of_a_value_that_is_no_credential_is_refused_and_writes_nothing() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={})
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await service.apply_env_change({_SETTING: _BARE, "OTHER_KEY": "v"})

    assert str(refused.value) == _REFUSAL
    assert store.env_writes == []
    assert admin.calls == 0


async def test_a_save_of_a_credential_of_the_item_s_connector_is_written_with_no_connector_installed() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({_SETTING: _VALID})

    assert store.env == {_SETTING: _VALID}


async def test_a_save_carrying_the_stored_value_unchanged_is_not_read_again() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={_SETTING: _BARE})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({_SETTING: _BARE, "OTHER_KEY": "v"})

    assert store.env == {_SETTING: _BARE, "OTHER_KEY": "v"}


async def test_a_save_clearing_the_setting_is_written() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={_SETTING: _VALID})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({_SETTING: ""})

    assert store.env == {_SETTING: ""}


async def test_the_install_that_brings_the_kind_is_refused_before_the_env_and_the_manifest_are_written() -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await service.apply_env_and_change(_prepare({_SETTING: _BARE}))

    assert str(refused.value) == _REFUSAL
    assert store.env_writes == []
    assert store.persisted == []
    assert admin.calls == 0


async def test_an_install_s_derived_write_of_such_a_value_is_refused() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={})
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await service.apply_derived_env_change(lambda _stored: {_SETTING: _BARE})

    assert str(refused.value) == _REFUSAL
    assert store.env_writes == []


async def test_a_profile_s_save_of_such_a_value_is_refused() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={})
    service, _admin, _bus = _service(store)
    ownership = await service.deployment_ownership("validate_profile_env")

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await service.validate_profile_env({_SETTING: _BARE}, ownership)

    assert str(refused.value) == _REFUSAL


async def test_a_profile_s_apply_of_such_a_value_is_refused_and_replaces_nothing() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={"KEPT": "1"})
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await service.apply_replace_env({_SETTING: _BARE}, save_previous=_no_previous, build_and_swap=_no_swap)

    assert str(refused.value) == _REFUSAL
    assert store.env == {"KEPT": "1"}
    assert store.env_writes == []


async def test_a_profile_s_apply_of_a_credential_is_applied() -> None:
    store = FakeConfigStore(manifest=dict(_LOADING), env={})
    service, _admin, _bus = _service(store)

    await service.apply_replace_env({_SETTING: _VALID}, save_previous=_no_previous, build_and_swap=_no_swap)

    assert store.env == {_SETTING: _VALID}


async def test_a_registered_kind_the_manifest_does_not_load_decides_nothing() -> None:
    kind = NeutralKind("signing", signin_connector="neutral_signin", signin_fallback_setting=_SETTING)
    kind_registry.register_agent_kind(
        kind, kind_item("signing", connector=SIGNIN_CONNECTOR, signin_fallback_setting=_SETTING)
    )
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    try:
        await service.apply_env_change({_SETTING: _BARE})
    finally:
        kind_registry.reset_kind_registry()

    assert store.env == {_SETTING: _BARE}
