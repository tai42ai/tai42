"""The settings groups a backend dispatches by, and the manifest key of them the host shares.

What each mixin has to preserve is the ENV SURFACE of each side that inherits it:
same names, same defaults, same reload classes, each under its own prefix. The
mixins themselves must stay out of the settings registry, since their field names are
unprefixed and belong to no side.
"""

from __future__ import annotations

import pytest
from pydantic_settings import SettingsConfigDict

from tai42_kit.backend import BackendDispatchSettings
from tai42_kit.backend.settings import BackendManifestSettings
from tai42_kit.settings import registered_settings

from ..registered_groups import registered_fields  # noqa: TID252 shared across the suite's packages


class _HostSettings(BackendManifestSettings):
    model_config = SettingsConfigDict(env_prefix="HOSTSIDE_")


class _AdapterSettings(BackendDispatchSettings):
    model_config = SettingsConfigDict(env_prefix="ADAPTERSIDE_")


def test_defaults_are_declared_once_for_every_side() -> None:
    adapter = _AdapterSettings()

    assert _HostSettings().manifest_key == adapter.manifest_key == "MANIFEST_KEY"
    assert adapter.task_timeout == 300
    assert adapter.tool_name_arg == "backend_tool_name"


def test_each_side_keeps_its_own_env_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    # ``model_config`` merges down the MRO, so the subclass's prefix wins.
    monkeypatch.setenv("HOSTSIDE_MANIFEST_KEY", "HOST_KEY")
    monkeypatch.setenv("ADAPTERSIDE_MANIFEST_KEY", "ADAPTER_KEY")

    assert _HostSettings().manifest_key == "HOST_KEY"
    assert _AdapterSettings().manifest_key == "ADAPTER_KEY"


def test_boot_pinned_fields_are_recycle_class() -> None:
    # A forked child reads the env key it was given, a queued job carries the kwarg
    # name the producer used, and a worker binds its job budget when it starts, so
    # none converges in-process.
    fields = registered_fields("_AdapterSettings")
    assert fields["manifest_key"].reload_class == "recycle"  # pyright: ignore[reportAttributeAccessIssue]
    assert fields["tool_name_arg"].reload_class == "recycle"  # pyright: ignore[reportAttributeAccessIssue]
    assert fields["task_timeout"].reload_class == "recycle"  # pyright: ignore[reportAttributeAccessIssue]


def test_the_job_budget_is_positive_and_described() -> None:
    with pytest.raises(ValueError, match="greater than 0"):
        _AdapterSettings(task_timeout=0)
    description = BackendDispatchSettings.model_fields["task_timeout"].description
    assert description is not None
    assert "job budget" in description


def test_the_mixins_themselves_never_register() -> None:
    # Their field names are unprefixed and belong to no side; only the concrete
    # per-side subclasses are real env groups.
    names = {info.name for info in registered_settings()}
    assert names.isdisjoint({"BackendManifestSettings", "BackendDispatchSettings"})
    assert {"_HostSettings", "_AdapterSettings"} <= names


def test_the_host_side_registers_the_manifest_key_alone() -> None:
    assert set(registered_fields("_HostSettings")) == {"manifest_key"}


def test_a_backend_registers_the_full_field_set() -> None:
    fields = registered_fields("_AdapterSettings")
    assert set(fields) == {"manifest_key", "task_timeout", "tool_name_arg"}
    assert fields["manifest_key"].env_var == "ADAPTERSIDE_MANIFEST_KEY"  # pyright: ignore[reportAttributeAccessIssue]
