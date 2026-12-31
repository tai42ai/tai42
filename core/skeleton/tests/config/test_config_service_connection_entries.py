"""A write of an installed kind's connections setting: refused unless its value is a list of the kind's entries.

Every env write of :class:`~tai42_skeleton.config.service.ConfigService` is read: the settings
page's save and the restore (``apply_env_change``), the install (``apply_env_and_change``, and
``apply_derived_env_change`` for its env-only step), a profile's save (``validate_profile_env``)
and its apply (``apply_replace_env``). The refusal is ``<setting>: <the schema's refusals>``; the
check is change-aware: a value the stored env already holds is not read again.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import ConnectionsSetting

from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.sessions import kind_registry

from .._worker_bus import disable_bus
from ..operations.sessions._kinds import LabelledEntries, NeutralKind, kind_item
from .fake_pipeline import FakeConfigStore, _service

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_SETTING = "NEUTRAL_CONNECTIONS"
_VALID = json.dumps([{"connection_id": "conn-a", "label": "first"}, {"connection_id": "conn-b", "label": "second"}])
_BARE = json.dumps(["conn-a"])
_BARE_REFUSAL = f"{_SETTING}: 0: Input should be an object"


@pytest.fixture(autouse=True)
def listing_kind(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """An installed kind whose connections setting is ``NEUTRAL_CONNECTIONS``, its entries labelled."""
    disable_bus(monkeypatch)
    kind_registry.reset_kind_registry()
    kind = NeutralKind("listing", connections_setting=ConnectionsSetting(name=_SETTING, entries=LabelledEntries))
    kind_registry.register_agent_kind(kind, kind_item("listing"))
    yield
    kind_registry.reset_kind_registry()


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        (_BARE, _BARE_REFUSAL),
        ('{"conn-a": 1}', f"{_SETTING}: Input should be a valid array"),
        ("not json", f"{_SETTING}: Invalid JSON: expected ident at line 1 column 2"),
        (
            '[{"connection_id": "", "label": "x"}]',
            f"{_SETTING}: 0.connection_id: String should have at least 1 character",
        ),
        ('[{"connection_id": "conn-a"}]', f"{_SETTING}: 0.label: Field required"),
        ('[{"connection_id": "conn-a", "label": "x", "extra": 1}]', f"{_SETTING}: 0: Extra inputs are not permitted"),
        (
            '[{"connection_id": "conn-a", "label": "x"}, {"connection_id": "conn-b", "label": "x"}]',
            f"{_SETTING}: Value error, label x is named twice",
        ),
    ],
)
async def test_a_save_of_a_value_the_kind_s_entries_refuse_is_refused_and_writes_nothing(
    value: str, refusal: str
) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await service.apply_env_change({_SETTING: value, "OTHER_KEY": "v"})

    assert str(refused.value) == refusal
    assert store.env_writes == []
    assert admin.calls == 0


async def test_a_save_of_such_a_value_under_another_spelling_of_the_setting_is_refused() -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={})
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await service.apply_env_change({_SETTING.lower(): _BARE})

    assert str(refused.value) == _BARE_REFUSAL
    assert store.env_writes == []


@pytest.mark.parametrize("stored", [{}, {_SETTING: _BARE}], ids=["none stored", "over a refused one"])
async def test_a_save_of_a_list_of_the_kind_s_entries_is_written(stored: dict[str, str]) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env=dict(stored))
    service, _admin, _bus = _service(store)

    await service.apply_env_change({_SETTING: _VALID})

    assert store.env == {_SETTING: _VALID}


async def test_a_save_carrying_the_stored_value_unchanged_is_not_read_again() -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={_SETTING: _BARE})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({_SETTING: _BARE, "OTHER_KEY": "v"})

    assert store.env == {_SETTING: _BARE, "OTHER_KEY": "v"}


async def test_a_save_clearing_the_setting_is_written() -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={_SETTING: _VALID})
    service, _admin, _bus = _service(store)

    await service.apply_env_change({_SETTING: ""})

    assert store.env == {_SETTING: ""}


async def _install(service: ConfigService, changes: dict[str, str]) -> object:
    def mutator(document: dict[str, Any]) -> None:
        document["mcp"] = []

    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return changes, mutator

    return await service.apply_env_and_change(prepare)


async def _derived_install(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.apply_derived_env_change(lambda _stored: changes)


async def _no_previous(_stored: dict[str, str]) -> None:
    return None


async def _no_swap(_env: dict[str, str], *, ownership: DeploymentOwnership, **_: Any) -> Epoch:
    return Epoch(number=0)


async def _profile_save(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.validate_profile_env(changes, await service.deployment_ownership("validate_profile_env"))


async def _profile_apply(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.apply_replace_env(changes, save_previous=_no_previous, build_and_swap=_no_swap)


_DOORS: dict[str, Callable[[ConfigService, dict[str, str]], Awaitable[object]]] = {
    "install": _install,
    "install's derived write": _derived_install,
    "profile's save": _profile_save,
    "profile's apply": _profile_apply,
}


@pytest.mark.parametrize("door", list(_DOORS))
async def test_every_other_write_of_such_a_value_is_refused_and_writes_nothing(door: str) -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={"KEPT": "1"})
    service, _admin, _bus = _service(store)

    with pytest.raises(ValueError, match=_SETTING) as refused:
        await _DOORS[door](service, {_SETTING: _BARE})

    assert str(refused.value) == _BARE_REFUSAL
    assert store.env == {"KEPT": "1"}
    assert store.env_writes == []
    assert store.persisted == []
