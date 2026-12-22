"""An env write leaving a value its registered setting refuses: refused before anything is written, naming the setting.

Every env write of :class:`~tai42_skeleton.config.service.ConfigService` is read: the save
(``apply_env_change``), the derived change, the combined env and manifest write, a profile's save
and a profile's apply. The check is change-aware: a value the stored env already holds blocks no
write of another key.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any, Self

import pytest
from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from tai42_kit.logging.settings import LoggingSettings
from tai42_kit.settings import TaiBaseSettings, registered_settings
from tai42_kit.settings.registry import registrations_kept

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.marketplace.env_apply import EnvWrite, revert_env_write
from tai42_skeleton.plugins.settings import HostedUiSettings

from .._worker_bus import disable_bus
from .fake_pipeline import FakeConfigStore, _service

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_NOT_AN_INTEGER = "Input should be a valid integer, unable to parse string as an integer"
_NOT_A_BOOLEAN = "Input should be a valid boolean, unable to interpret input"
_PAIR_REFUSAL = "NeutralPairSettings: Value error, NEUTRAL_PAIR_LOW must not exceed NEUTRAL_PAIR_HIGH"


@pytest.fixture(autouse=True)
def _groups(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Neutral groups beside the platform's own: a pair judged together, a second group, one with required settings."""
    disable_bus(monkeypatch)
    names = {info.qualname for info in registered_settings()}
    for cls in (HostedUiSettings, LoggingSettings, AccessControlSettings):
        assert f"{cls.__module__}.{cls.__qualname__}" in names
    with registrations_kept():

        class NeutralPairSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="NEUTRAL_PAIR_")

            low: int = 1
            high: int = 5

            @model_validator(mode="after")
            def _ordered(self) -> Self:
                if self.low > self.high:
                    raise ValueError("NEUTRAL_PAIR_LOW must not exceed NEUTRAL_PAIR_HIGH")
                return self

        class NeutralSizeSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="NEUTRAL_SIZE_")

            limit: int = 1

        class NeutralFeatureSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="NEUTRAL_FEATURE_")

            host: str
            port: int = Field(gt=0)

        yield


async def _save(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.apply_env_change(changes)


async def _derived_change(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.apply_derived_env_change(lambda _stored: changes)


async def _combined_write(service: ConfigService, changes: dict[str, str]) -> object:
    def mutator(document: dict[str, Any]) -> None:
        document["mcp"] = []

    async def prepare(_stored: dict[str, str]) -> tuple[dict[str, str], Callable[[dict[str, Any]], None]]:
        return changes, mutator

    return await service.apply_env_and_change(prepare)


async def _profile_save(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.validate_profile_env(changes, await service.deployment_ownership("validate_profile_env"))


async def _no_previous(_stored: dict[str, str]) -> None:
    pytest.fail("a refused profile is not snapshotted")


async def _no_swap(_env: dict[str, str], *, ownership: DeploymentOwnership) -> Epoch:
    pytest.fail("a refused profile is not built")


async def _profile_apply(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.apply_replace_env(changes, save_previous=_no_previous, build_and_swap=_no_swap)


_DOORS: dict[str, Callable[[ConfigService, dict[str, str]], Awaitable[object]]] = {
    "save": _save,
    "derived change": _derived_change,
    "combined write": _combined_write,
    "profile's save": _profile_save,
    "profile's apply": _profile_apply,
}


async def _refusal(changes: dict[str, str], *, stored: dict[str, str] | None = None, door: str = "save") -> str:
    """The refusal of ``changes`` through ``door``, once nothing was written and nothing reloaded."""
    before = dict(stored or {})
    store = FakeConfigStore(manifest={"mcp": []}, env=dict(before))
    service, admin, _bus = _service(store)

    with pytest.raises(ValueError, match=":") as refused:
        await _DOORS[door](service, changes)

    assert store.env == before
    assert store.env_writes == []
    assert store.persisted == []
    assert admin.calls == 0
    return str(refused.value)


async def _saved(changes: dict[str, str], *, stored: dict[str, str]) -> dict[str, str]:
    """The stored env, empties dropped, after a save of ``changes`` that goes through."""
    store = FakeConfigStore(manifest={"mcp": []}, env=dict(stored))
    service, admin, _bus = _service(store)

    await service.apply_env_change(changes)

    assert admin.calls == 1
    return {name: value for name, value in store.env.items() if value != ""}


@pytest.mark.parametrize(
    ("name", "value", "rule"),
    [
        ("HOSTED_UI_LOGIN_PATH", "login", "Value error, HOSTED_UI_LOGIN_PATH must be a same-origin path"),
        ("TAI_LOG_LEVEL", "bogus", "Value error, Invalid log level"),
        ("ACCESS_CONTROL_ENABLE", "maybe", _NOT_A_BOOLEAN),
        ("ACCESS_CONTROL_CACHE_SIZE", "x", _NOT_AN_INTEGER),
    ],
)
async def test_a_value_its_setting_refuses_is_refused_naming_the_variable(name: str, value: str, rule: str) -> None:
    refusal = await _refusal({name: value, "OTHER_KEY": "v"})

    assert refusal.startswith(f"{name}: {rule}")
    assert "\n" not in refusal


@pytest.mark.parametrize("door", list(_DOORS))
async def test_every_env_write_refuses_it(door: str) -> None:
    refusal = await _refusal({"NEUTRAL_SIZE_LIMIT": "x"}, stored={"KEPT": "1"}, door=door)

    assert refusal == f"NEUTRAL_SIZE_LIMIT: {_NOT_AN_INTEGER}"


@pytest.mark.parametrize("door", list(_DOORS))
async def test_a_write_breaking_a_pair_judged_together_is_refused(door: str) -> None:
    refusal = await _refusal({"NEUTRAL_PAIR_LOW": "4", "NEUTRAL_PAIR_HIGH": "3"}, door=door)

    assert refusal == _PAIR_REFUSAL


async def test_a_write_breaking_a_pair_with_its_stored_half_is_refused() -> None:
    assert await _refusal({"NEUTRAL_PAIR_LOW": "4"}, stored={"NEUTRAL_PAIR_HIGH": "3"}) == _PAIR_REFUSAL


async def test_a_write_removing_the_value_a_pair_stands_on_is_refused() -> None:
    stored = {"NEUTRAL_PAIR_LOW": "8", "NEUTRAL_PAIR_HIGH": "9"}

    assert await _refusal({"NEUTRAL_PAIR_HIGH": ""}, stored=stored) == _PAIR_REFUSAL


async def test_a_write_leaving_two_groups_unreadable_names_both() -> None:
    refusal = await _refusal({"NEUTRAL_SIZE_LIMIT": "x", "NEUTRAL_PAIR_LOW": "9"})

    assert refusal.splitlines() == [f"NEUTRAL_SIZE_LIMIT: {_NOT_AN_INTEGER}", _PAIR_REFUSAL]


async def test_a_stored_bad_value_blocks_no_write_of_another_key_and_can_be_corrected() -> None:
    stored = {"NEUTRAL_SIZE_LIMIT": "x", "NEUTRAL_PAIR_LOW": "9"}

    assert await _saved({"OTHER_KEY": "v"}, stored=stored) == {**stored, "OTHER_KEY": "v"}
    assert await _saved({"NEUTRAL_SIZE_LIMIT": "3"}, stored=stored) == {**stored, "NEUTRAL_SIZE_LIMIT": "3"}
    assert await _saved({"NEUTRAL_SIZE_LIMIT": ""}, stored=stored) == {"NEUTRAL_PAIR_LOW": "9"}


async def test_a_stored_bad_value_replaced_by_another_bad_value_is_refused() -> None:
    refusal = await _refusal({"NEUTRAL_SIZE_LIMIT": "y"}, stored={"NEUTRAL_SIZE_LIMIT": "x"})

    assert refusal == f"NEUTRAL_SIZE_LIMIT: {_NOT_AN_INTEGER}"


_FEATURE = {"NEUTRAL_FEATURE_HOST": "h", "NEUTRAL_FEATURE_PORT": "1"}


async def test_a_feature_s_required_settings_are_set_one_by_one_and_cleared() -> None:
    both = _FEATURE

    assert await _saved({"NEUTRAL_FEATURE_HOST": "h"}, stored={}) == {"NEUTRAL_FEATURE_HOST": "h"}
    assert await _saved({"NEUTRAL_FEATURE_PORT": ""}, stored=both) == {"NEUTRAL_FEATURE_HOST": "h"}
    assert await _saved(dict.fromkeys(both, ""), stored=both) == {}


async def test_a_profile_without_a_configured_feature_s_required_settings_is_let_through() -> None:
    service, _admin, _bus = _service(FakeConfigStore(manifest={"mcp": []}, env=dict(_FEATURE)))

    await _profile_save(service, {"OTHER_KEY": "v"})


async def test_a_failed_install_s_undo_clears_the_required_settings_it_wrote() -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={"KEPT": "1", **_FEATURE})
    service, _admin, _bus = _service(store)

    await revert_env_write(service, store, EnvWrite(values={name: ("", value) for name, value in _FEATURE.items()}))

    assert {name: value for name, value in store.env.items() if value != ""} == {"KEPT": "1"}


async def test_a_group_registered_after_its_value_was_stored_is_read_from_the_next_write_on() -> None:
    late = {"NEUTRAL_LATE_LIMIT": "x"}
    assert await _saved(late, stored={}) == late

    class NeutralLateSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NEUTRAL_LATE_")

        limit: int = 1

    assert await _saved({"OTHER_KEY": "v"}, stored=late) == {**late, "OTHER_KEY": "v"}
    assert await _refusal(late) == f"NEUTRAL_LATE_LIMIT: {_NOT_AN_INTEGER}"
