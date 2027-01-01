"""An env write leaving a value its settings group refuses: refused before anything is written, naming the setting.

The env writes of :class:`~tai42_skeleton.config.service.service.ConfigService` are read: the save
(``apply_env_change``), the derived change, the combined env and manifest write, a profile's save
and a profile's apply; the marketplace's own write and its undo, and the apply of ``@previous``, are
not. The settings of each named database, FastMCP's and the checkpoint store's default connection are
read as the registered groups are. The check is change-aware: a group that could not be read before a
write refuses only what it names of the settings the write changes. The apply of ``@previous`` also
puts back key material the stored env no longer holds, which every other write is refused.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, Self

import pytest
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from tai42_contract.settings_profiles import SettingsProfileBody
from tai42_kit.logging.settings import LoggingSettings
from tai42_kit.settings import TaiBaseSettings, registered_settings, settings_value_refusals
from tai42_kit.settings.testing import registrations_kept

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import instance
from tai42_skeleton.app.epoch import Epoch
from tai42_skeleton.config.boundary import refuse_incomplete_admin_pair
from tai42_skeleton.config.deployment_env import DeploymentOwnership
from tai42_skeleton.config.service import validation
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.marketplace.env_apply import EnvWrite, apply_provides_change
from tai42_skeleton.marketplace.unwind import _put_config_back
from tai42_skeleton.operations import BadRequestError, versioning_gate
from tai42_skeleton.operations import settings_profiles as profile_ops
from tai42_skeleton.plugins.settings import HostedUiSettings
from tai42_skeleton.settings_profiles.store import SettingsProfileStoreView

from .._fakes.memory_versioned_store import MemoryVersionedStore
from .._worker_bus import disable_bus
from ..marketplace._specs import make_spec
from .fake_pipeline import FakeConfigStore, _service

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

_NOT_AN_INTEGER = "Input should be a valid integer, unable to parse string as an integer"
_NOT_A_BOOLEAN = "Input should be a valid boolean, unable to interpret input"
_PAIR_REFUSAL = "NeutralPairSettings: Value error, NEUTRAL_PAIR_LOW must not exceed NEUTRAL_PAIR_HIGH"


@pytest.fixture(autouse=True)
def _groups(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Neutral groups beside the platform's own.

    A pair judged together, a second group, two with required settings, one holding every shape of
    fault that hides another: a value that is no JSON, a nested group and two pairs.
    """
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

        class NeutralGuardedSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="NEUTRAL_GUARDED_")

            host: str
            low: int = 1
            high: int = 5

            @model_validator(mode="after")
            def _ordered(self) -> Self:
                if self.low > self.high:
                    raise ValueError("NEUTRAL_GUARDED_LOW must not exceed NEUTRAL_GUARDED_HIGH")
                return self

        class NeutralInnerSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="NEUTRAL_INNER_")

            port: int = 1

        class NeutralWideSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="NEUTRAL_WIDE_")

            inner: NeutralInnerSettings = Field(default_factory=NeutralInnerSettings)
            names: list[str] = Field(default_factory=list)
            size: int = 1
            low: int = 1
            high: int = 5
            first: int = 1
            last: int = 5

            @model_validator(mode="after")
            def _ordered(self) -> Self:
                if self.low > self.high:
                    raise ValueError("NEUTRAL_WIDE_LOW must not exceed NEUTRAL_WIDE_HIGH")
                if self.first > self.last:
                    raise ValueError("NEUTRAL_WIDE_FIRST must not exceed NEUTRAL_WIDE_LAST")
                return self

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


async def _no_swap(_env: dict[str, str], *, ownership: DeploymentOwnership, **_: Any) -> Epoch:
    pytest.fail("a refused profile is not built")


async def _profile_apply(service: ConfigService, changes: dict[str, str]) -> object:
    return await service.apply_replace_env(changes, save_previous=_no_previous)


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


@pytest.mark.parametrize(
    ("stored", "correction"),
    [
        ({"NEUTRAL_WIDE_NAMES": "a,b", "NEUTRAL_WIDE_SIZE": "x"}, {"NEUTRAL_WIDE_NAMES": '["a"]'}),
        ({"NEUTRAL_INNER_PORT": "x", "NEUTRAL_WIDE_SIZE": "x"}, {"NEUTRAL_INNER_PORT": "2"}),
        ({"NEUTRAL_WIDE_SIZE": "x", "NEUTRAL_WIDE_LOW": "9"}, {"NEUTRAL_WIDE_SIZE": "2"}),
        ({"NEUTRAL_WIDE_LOW": "9", "NEUTRAL_WIDE_FIRST": "9"}, {"NEUTRAL_WIDE_LOW": "2"}),
    ],
    ids=["not JSON", "nested", "a field beside a pair", "the first of two pairs"],
)
async def test_one_of_two_stored_faults_of_a_group_can_be_corrected(
    stored: dict[str, str], correction: dict[str, str]
) -> None:
    assert await _saved(correction, stored=stored) == {**stored, **correction}


@pytest.mark.parametrize(
    ("name", "stored", "value", "rule"),
    [
        ("NEUTRAL_SIZE_LIMIT", "x", "y", _NOT_AN_INTEGER),
        ("NEUTRAL_WIDE_NAMES", "a,b", "c,d", "not valid JSON"),
    ],
    ids=["plain", "JSON"],
)
async def test_a_stored_bad_value_replaced_by_another_bad_value_is_refused(
    name: str, stored: str, value: str, rule: str
) -> None:
    assert await _refusal({name: value}, stored={name: stored}) == f"{name}: {rule}"


async def test_a_new_bad_value_beside_a_stored_one_of_its_group_is_refused_alone() -> None:
    refusal = await _refusal({"NEUTRAL_WIDE_LOW": "y"}, stored={"NEUTRAL_WIDE_SIZE": "x"})

    assert refusal == f"NEUTRAL_WIDE_LOW: {_NOT_AN_INTEGER}"


async def test_the_last_required_setting_of_a_feature_over_a_stored_broken_pair_is_refused() -> None:
    refusal = await _refusal({"NEUTRAL_GUARDED_HOST": "h"}, stored={"NEUTRAL_GUARDED_LOW": "9"})

    assert refusal == ("NeutralGuardedSettings: Value error, NEUTRAL_GUARDED_LOW must not exceed NEUTRAL_GUARDED_HIGH")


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

    await _put_config_back(
        service, store, None, EnvWrite(values={name: ("", value) for name, value in _FEATURE.items()})
    )

    assert {name: value for name, value in store.env.items() if value != ""} == {"KEPT": "1"}


async def test_a_failed_install_s_undo_puts_back_a_stored_value_its_setting_refuses() -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={"NEUTRAL_SIZE_LIMIT": "3"})
    service, _admin, _bus = _service(store)

    await _put_config_back(service, store, None, EnvWrite(values={"NEUTRAL_SIZE_LIMIT": ("x", "3")}))

    assert store.env == {"NEUTRAL_SIZE_LIMIT": "x"}


async def _provides_change(service: ConfigService, changes: dict[str, str]) -> object:
    return await apply_provides_change(
        service, make_spec(), lambda _document: None, env=changes, secret_keys=None, env_written=EnvWrite()
    )


async def test_an_update_s_value_the_loaded_version_refuses_is_judged_by_the_build_alone() -> None:
    store = FakeConfigStore(manifest={"mcp": []}, env={"NEUTRAL_SIZE_LIMIT": "3"})
    service, admin, _bus = _service(store)

    await _provides_change(service, {"NEUTRAL_SIZE_LIMIT": "unlimited"})

    assert store.env == {"NEUTRAL_SIZE_LIMIT": "unlimited"}
    assert admin.calls == 1


@pytest.mark.parametrize(
    ("write", "readings"), [(_provides_change, 0), (_combined_write, 2)], ids=["marketplace", "combined write"]
)
async def test_each_validation_of_a_combined_write_reads_the_groups_or_none_does(
    monkeypatch: pytest.MonkeyPatch,
    write: Callable[[ConfigService, dict[str, str]], Awaitable[object]],
    readings: int,
) -> None:
    """The validations: the first, and the one run again when its inputs moved."""
    service, _admin, _bus = _service(FakeConfigStore(manifest={"mcp": []}, env={}))
    done: list[str] = []

    def validated(env: dict[str, str]) -> None:
        done.append("validation")
        refuse_incomplete_admin_pair(env)

    def read(unregistered: Iterable[type[BaseSettings]]) -> object:
        done.append("reading")
        return settings_value_refusals(unregistered)

    async def moved(*_args: object, **_kwargs: object) -> None:
        monkeypatch.setenv("NEUTRAL_MOVED", "1")

    monkeypatch.setattr(validation, "refuse_incomplete_admin_pair", validated)
    monkeypatch.setattr(validation, "settings_value_refusals", read)
    monkeypatch.setattr(service, "_refuse_held_unpicks", moved)

    await write(service, {"NEUTRAL_SIZE_LIMIT": "3"})

    assert (done.count("validation"), done.count("reading")) == (2, readings)


async def test_a_group_registered_after_its_value_was_stored_is_read_from_the_next_write_on() -> None:
    late = {"NEUTRAL_LATE_LIMIT": "x"}
    assert await _saved(late, stored={}) == late

    class NeutralLateSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="NEUTRAL_LATE_")

        limit: int = 1

    assert await _saved({"OTHER_KEY": "v"}, stored=late) == {**late, "OTHER_KEY": "v"}
    assert await _refusal(late) == f"NEUTRAL_LATE_LIMIT: {_NOT_AN_INTEGER}"


_DATABASE_PORT = "TAI_DATABASE_DEFAULT_PG_PORT"
_OTHER_DATABASE_POOL = "TAI_DATABASE_MY_DB_PG_MAX_CONNECTIONS"


@pytest.mark.parametrize(
    ("name", "variable"),
    [
        (_DATABASE_PORT, _DATABASE_PORT),
        (_OTHER_DATABASE_POOL, _OTHER_DATABASE_POOL),
        (_DATABASE_PORT.lower(), _DATABASE_PORT),
    ],
    ids=["the default one", "an unbound one, its name holding _", "a lower-case spelling"],
)
async def test_a_named_database_s_value_is_refused_naming_its_variable(name: str, variable: str) -> None:
    assert await _refusal({name: "x"}) == f"{variable}: {_NOT_AN_INTEGER}"


async def test_a_database_s_bad_value_beside_another_database_s_stored_one_is_refused_alone() -> None:
    refusal = await _refusal({_OTHER_DATABASE_POOL: "x"}, stored={_DATABASE_PORT: "x"})

    assert refusal == f"{_OTHER_DATABASE_POOL}: {_NOT_AN_INTEGER}"


@pytest.mark.parametrize(
    ("name", "value", "line"),
    [
        ("FASTMCP_PORT", "x", f"FASTMCP_PORT: {_NOT_AN_INTEGER}"),
        (
            "FASTMCP_LOG_LEVEL",
            "bogus",
            "FASTMCP_LOG_LEVEL: Input should be 'DEBUG', 'INFO', 'WARNING', 'ERROR' or 'CRITICAL'",
        ),
        ("FASTMCP_DOCKET_CONCURRENCY", "x", f"FASTMCP_DOCKET_CONCURRENCY: {_NOT_AN_INTEGER}"),
        ("FASTMCP_DOCKET__CONCURRENCY", "x", "FASTMCP_DOCKET__CONCURRENCY: the value is refused (int_parsing)"),
    ],
)
async def test_a_fastmcp_value_is_refused_naming_its_variable(name: str, value: str, line: str) -> None:
    assert await _refusal({name: value}) == line


_DOCKET = "FASTMCP_DOCKET__CONCURRENCY"
_TRIGGER = "TAI_RATE_LIMIT_FAMILIES__TRIGGER__LIMIT"
_OTHER_FAMILY = "TAI_RATE_LIMIT_FAMILIES__OTHER__LIMIT"
_FAMILIES = "TAI_RATE_LIMIT_FAMILIES"
_TRIGGER_JSON = "TAI_RATE_LIMIT_FAMILIES__TRIGGER"
_DEFAULT_LIMIT = "TAI_RATE_LIMIT_DEFAULT_LIMIT"


@pytest.mark.parametrize(
    ("stored", "changes", "variable"),
    [
        ({"FASTMCP_PORT": "x"}, {_DOCKET: "y"}, _DOCKET),
        ({"FASTMCP_PORT": "x"}, {"FASTMCP_PORT": "", _DOCKET: "y"}, _DOCKET),
        ({"TAI_RATE_LIMIT_DEFAULT_LIMIT": "x"}, {_TRIGGER: "x"}, _TRIGGER),
        ({_OTHER_FAMILY: "x"}, {_TRIGGER: "x"}, _TRIGGER),
        ({_TRIGGER: "x"}, {_TRIGGER: "-1"}, _TRIGGER),
        ({_DOCKET: "x"}, {_DOCKET: "y"}, _DOCKET),
        (
            {_TRIGGER: "5", _DEFAULT_LIMIT: "x"},
            {_TRIGGER_JSON: '{"limit": "x"}', _DEFAULT_LIMIT: ""},
            _TRIGGER_JSON,
        ),
        (
            {_TRIGGER: "5", _DEFAULT_LIMIT: "x"},
            {_FAMILIES: '{"Trigger": {"limit": "x"}}', _DEFAULT_LIMIT: ""},
            _FAMILIES,
        ),
    ],
    ids=[
        "beside a stored one",
        "in the save that mends the other",
        "a family's",
        "another family's",
        "replaced",
        "replaced under the same rule",
        "over a good one of a longer name",
        "beside a good one of another spelling",
    ],
)
async def test_a_bad_value_by_a_delimited_name_is_refused_alone_in_an_unreadable_group(
    stored: dict[str, str], changes: dict[str, str], variable: str
) -> None:
    refusal = await _refusal(changes, stored=stored)

    assert refusal.startswith(f"{variable}: ")
    assert len(refusal.splitlines()) == 1


@pytest.mark.parametrize(
    ("stored", "changes"),
    [
        ({_OTHER_FAMILY: "x"}, {_TRIGGER: "5"}),
        ({_OTHER_FAMILY: "x", _TRIGGER: "x"}, {_OTHER_FAMILY: ""}),
        ({"FASTMCP_PORT": "x", _DOCKET: "y"}, {_DOCKET: "5"}),
        ({"FASTMCP_PORT": "x", _DOCKET: "y"}, {"FASTMCP_PORT": "7000"}),
        ({_TRIGGER: "5", _TRIGGER_JSON: '{"limit": "x"}'}, {_TRIGGER: "6"}),
        ({_FAMILIES: '{"Trigger": {"limit": "x"}}'}, {_TRIGGER: "6"}),
    ],
    ids=[
        "a good one beside it",
        "one of two removed",
        "the delimited one mended",
        "the other mended",
        "a good one of a longer name",
        "a good one of another spelling",
    ],
)
async def test_a_stored_bad_value_by_a_delimited_name_blocks_no_other_write(
    stored: dict[str, str], changes: dict[str, str]
) -> None:
    after = {name: value for name, value in {**stored, **changes}.items() if value != ""}

    assert await _saved(changes, stored=stored) == after


_POOL_PAIR = (
    "DatabaseSettings: Value error, TAI_DATABASE_DEFAULT_PG_MIN_CONNECTIONS (20) must not exceed "
    "TAI_DATABASE_DEFAULT_PG_MAX_CONNECTIONS (10)"
)


@pytest.mark.parametrize("stored", [{}, {"TAI_DATABASE_MY_DB_PG_PORT": "x"}], ids=["alone", "another one unreadable"])
async def test_a_database_s_pool_that_cannot_be_built_is_refused(stored: dict[str, str]) -> None:
    assert await _refusal({"TAI_DATABASE_DEFAULT_PG_MIN_CONNECTIONS": "20"}, stored=stored) == _POOL_PAIR


_CHECKPOINT = "LLM_PROVIDER_CHECKPOINT"
_CONN_STRING = "LLM_PROVIDER_CHECKPOINT_CONN_STRING"


@pytest.mark.parametrize(
    ("stored", "changes", "line"),
    [
        ({}, {"REDIS_MAX_CONNECTIONS": "x"}, f"REDIS_MAX_CONNECTIONS: {_NOT_AN_INTEGER}"),
        ({_CHECKPOINT: "postgres"}, {"PG_PORT": "x"}, f"PG_PORT: {_NOT_AN_INTEGER}"),
        ({"PG_PORT": "x"}, {_CHECKPOINT: "postgres"}, f"PG_PORT: {_NOT_AN_INTEGER}"),
        (
            {"REDIS_MAX_CONNECTIONS": "x", _CONN_STRING: "redis://h"},
            {_CONN_STRING: ""},
            f"REDIS_MAX_CONNECTIONS: {_NOT_AN_INTEGER}",
        ),
        ({}, {_CHECKPOINT: "null"}, f"{_CHECKPOINT}: Input should be a valid string"),
    ],
    ids=[
        "the default store's",
        "the chosen store's",
        "of a store chosen now",
        "of a conn string removed",
        "of no store, which is refused itself",
    ],
)
async def test_a_value_the_checkpoint_store_s_default_connection_refuses_is_refused(
    stored: dict[str, str], changes: dict[str, str], line: str
) -> None:
    assert await _refusal(changes, stored=stored) == line


@pytest.mark.parametrize(
    ("stored", "changes"),
    [
        ({}, {"PG_PORT": "x"}),
        ({_CONN_STRING: "redis://h"}, {"REDIS_MAX_CONNECTIONS": "x"}),
        ({_CHECKPOINT: "memory"}, {"REDIS_MAX_CONNECTIONS": "x"}),
        ({"REDIS_MAX_CONNECTIONS": "x"}, {"OTHER_KEY": "v"}),
        ({"REDIS_MAX_CONNECTIONS": "x"}, {"REDIS_MAX_CONNECTIONS": "5"}),
        ({_CHECKPOINT: "null"}, {"OTHER_KEY": "v"}),
        (
            {"REDIS_MAX_CONNECTIONS": "x", "LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES": "x"},
            {"LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES": "20000"},
        ),
    ],
    ids=[
        "another store's",
        "under a conn string",
        "of a store with no connection",
        "a stored one, another key written",
        "a stored one mended",
        "no store stored, another key written",
        "a stored one, another checkpoint setting mended",
    ],
)
async def test_a_connection_value_the_checkpoint_store_does_not_read_or_the_write_did_not_make_is_stored(
    stored: dict[str, str], changes: dict[str, str]
) -> None:
    after = {name: value for name, value in {**stored, **changes}.items() if value != ""}

    assert await _saved(changes, stored=stored) == after


@pytest.mark.parametrize("name", [_DATABASE_PORT, "FASTMCP_PORT"])
async def test_a_stored_bad_value_of_a_database_or_fastmcp_blocks_no_other_write_and_is_mended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    """The stored env is the working directory's ``.env``, the env file both declare."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"{name}=x\n")
    monkeypatch.setattr(ConfigService, "_stored_env_file", lambda _self: str(tmp_path / ".env"))
    stored = {name: "x"}

    assert await _saved({"OTHER_KEY": "v"}, stored=stored) == {**stored, "OTHER_KEY": "v"}
    assert await _saved({name: "7000"}, stored=stored) == {name: "7000"}
    assert await _saved({name: ""}, stored=stored) == {}


@pytest.mark.parametrize(("put_back", "readings"), [(False, 3), (True, 0)], ids=["judged", "put back"])
async def test_each_validation_of_a_profile_s_apply_reads_the_groups_or_none_does(
    monkeypatch: pytest.MonkeyPatch, put_back: bool, readings: int
) -> None:
    """The validations: the first, the one run again when its inputs moved, and the one right before the build."""
    service, _admin, _bus = _service(FakeConfigStore(manifest={"mcp": []}, env={}))
    done: list[str] = []

    def validated(env: dict[str, str]) -> None:
        done.append("validation")
        refuse_incomplete_admin_pair(env)

    def read(unregistered: Iterable[type[BaseSettings]]) -> object:
        done.append("reading")
        return settings_value_refusals(unregistered)

    async def moved(*_args: object, **_kwargs: object) -> None:
        monkeypatch.setenv("NEUTRAL_MOVED", "1")

    async def moved_again(_stored: dict[str, str]) -> None:
        monkeypatch.setenv("NEUTRAL_MOVED", "2")

    monkeypatch.setattr(validation, "refuse_incomplete_admin_pair", validated)
    monkeypatch.setattr(validation, "settings_value_refusals", read)
    monkeypatch.setattr(service, "_refuse_held_unpicks", moved)

    await service.apply_replace_env(
        {"NEUTRAL_SIZE_LIMIT": "3"}, save_previous=moved_again, puts_back_what_stood=put_back
    )

    assert (done.count("validation"), done.count("reading")) == (3, readings)


async def _swapped(_env: dict[str, str], *, ownership: DeploymentOwnership, **_: Any) -> Epoch:
    return Epoch(number=1)


@pytest.fixture
def profiles(monkeypatch: pytest.MonkeyPatch) -> SettingsProfileStoreView:
    view = SettingsProfileStoreView(MemoryVersionedStore())
    monkeypatch.setattr(versioning_gate, "component_store_configured", lambda _component: True)
    monkeypatch.setattr(profile_ops, "settings_profile_store", lambda: view)
    return view


async def _applied(monkeypatch: pytest.MonkeyPatch, store: FakeConfigStore, name: str) -> None:
    """Apply the saved profile ``name`` over ``store`` through its operation, the epoch build left out."""
    service, _admin, bus = _service(store)
    pipeline = service.apply_replace_env

    async def unbuilt(profile_env: dict[str, str], **kwargs: Any) -> object:
        return await pipeline(profile_env, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(service, "apply_replace_env", unbuilt)
        patched.setattr(ConfigService, "from_app", classmethod(lambda _cls: service))
        patched.setattr(instance.app, "_bus", bus)
        await profile_ops.apply_profile(name)


async def test_the_previous_env_is_put_back_with_a_value_its_setting_refuses(
    monkeypatch: pytest.MonkeyPatch, profiles: SettingsProfileStoreView
) -> None:
    before = {"NEUTRAL_SIZE_LIMIT": "x", "TAI_LOG_LEVEL": "bogus", "KEPT": "1"}
    await profiles.create_profile("p", SettingsProfileBody(env={"KEPT": "2"}, secret_keys=[]))
    store = FakeConfigStore(manifest={"mcp": []}, env=dict(before))

    await _applied(monkeypatch, store, "p")
    assert store.env == {"KEPT": "2"}
    await _applied(monkeypatch, store, "@previous")

    assert store.env == before


async def test_the_previous_env_is_put_back_with_the_key_material_the_applied_profile_dropped(
    monkeypatch: pytest.MonkeyPatch, profiles: SettingsProfileStoreView
) -> None:
    before = {"CONNECTORS_KEK": "provisioned", "KEPT": "1"}
    await profiles.create_profile("p", SettingsProfileBody(env={"KEPT": "2"}, secret_keys=[]))
    store = FakeConfigStore(manifest={"mcp": []}, env=dict(before))

    await _applied(monkeypatch, store, "p")
    assert store.env == {"KEPT": "2"}
    await _applied(monkeypatch, store, "@previous")

    assert store.env == before


async def test_the_previous_env_does_not_replace_key_material_stored_since(
    monkeypatch: pytest.MonkeyPatch, profiles: SettingsProfileStoreView
) -> None:
    await profiles.create_profile("p", SettingsProfileBody(env={"KEPT": "2"}, secret_keys=[]))
    store = FakeConfigStore(manifest={"mcp": []}, env={"CONNECTORS_KEK": "provisioned"})
    await _applied(monkeypatch, store, "p")
    store.env["CONNECTORS_KEK"] = "provisioned-since"

    with pytest.raises(BadRequestError, match=r"CHANGES key-material keys.*CONNECTORS_KEK"):
        await _applied(monkeypatch, store, "@previous")

    assert store.env == {"KEPT": "2", "CONNECTORS_KEK": "provisioned-since"}


async def test_another_profile_setting_key_material_the_store_does_not_hold_is_not_applied(
    monkeypatch: pytest.MonkeyPatch, profiles: SettingsProfileStoreView
) -> None:
    await profiles.create_profile("p", SettingsProfileBody(env={"CONNECTORS_KEK": "new"}, secret_keys=[]))
    store = FakeConfigStore(manifest={"mcp": []}, env={"KEPT": "1"})

    with pytest.raises(BadRequestError, match=r"CHANGES key-material keys.*CONNECTORS_KEK"):
        await _applied(monkeypatch, store, "p")

    assert store.env == {"KEPT": "1"}


async def test_another_profile_holding_a_value_its_setting_refuses_is_not_applied(
    monkeypatch: pytest.MonkeyPatch, profiles: SettingsProfileStoreView
) -> None:
    await profiles.create_profile("p", SettingsProfileBody(env={"NEUTRAL_SIZE_LIMIT": "x"}, secret_keys=[]))
    store = FakeConfigStore(manifest={"mcp": []}, env={"KEPT": "1"})

    with pytest.raises(BadRequestError, match=f"^NEUTRAL_SIZE_LIMIT: {_NOT_AN_INTEGER}$"):
        await _applied(monkeypatch, store, "p")

    assert store.env == {"KEPT": "1"}
