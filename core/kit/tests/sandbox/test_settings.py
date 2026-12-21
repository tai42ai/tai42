"""``SandboxDispatchSettings`` — the sandbox lifecycle knob, declared once.

The mixin carries the NAMES and DEFAULTS every provider group shares while each
concrete group keeps its own ``env_prefix``; the abstract mixin itself stays out
of the settings registry.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from pydantic_settings import SettingsConfigDict

from tai42_kit.sandbox import SandboxDispatchSettings, SandboxSettings
from tai42_kit.settings import registered_settings

from ..registered_groups import registered_fields  # noqa: TID252 shared across the suite's packages
from .seam_provider import BareSandbox


class _DockerSandboxSettings(SandboxDispatchSettings):
    model_config = SettingsConfigDict(env_prefix="SANDBOX_DOCKER_")


class _LocalSandboxSettings(SandboxDispatchSettings):
    model_config = SettingsConfigDict(env_prefix="SANDBOX_LOCAL_")


def test_defaults_are_declared_once_for_every_provider() -> None:
    for settings in (_DockerSandboxSettings(), _LocalSandboxSettings()):
        assert settings.reap_interval_seconds == 300


def test_each_provider_keeps_its_own_env_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_DOCKER_REAP_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("SANDBOX_LOCAL_REAP_INTERVAL_SECONDS", "120")

    assert _DockerSandboxSettings().reap_interval_seconds == 60
    assert _LocalSandboxSettings().reap_interval_seconds == 120


def test_the_mixin_itself_never_registers() -> None:
    names = {info.name for info in registered_settings()}
    assert "SandboxDispatchSettings" not in names
    assert {"_DockerSandboxSettings", "_LocalSandboxSettings"} <= names


def test_each_provider_registers_the_full_field_set() -> None:
    fields = registered_fields("_DockerSandboxSettings")
    assert set(fields) == {"reap_interval_seconds"}


class _CustomDispatch(SandboxDispatchSettings):
    model_config = SettingsConfigDict(env_prefix="SANDBOX_SYNTHETIC_")


def test_a_managed_sandbox_exposes_its_dispatch_settings_as_the_contract_property() -> None:
    class _SyntheticSandbox(BareSandbox):
        def dispatch_settings(self) -> SandboxDispatchSettings:
            return _CustomDispatch(reap_interval_seconds=9)

    sandbox = _SyntheticSandbox()
    assert sandbox.reap_interval_seconds == 9


def test_an_egress_allow_list_of_host_names_and_cidrs_is_kept() -> None:
    allowed = ["example.com", "a-1.example.org", "10.0.0.0/8", "192.0.2.1", "2001:db8::/32"]

    assert SandboxSettings(egress_allow=allowed).egress_allow == allowed


@pytest.mark.parametrize("entry", ["not a host", "-leading.example.com", "example..com", "10.0.0.0/33"])
def test_an_egress_allow_entry_neither_a_host_name_nor_a_cidr_is_refused(entry: str) -> None:
    with pytest.raises(ValidationError, match=f"egress_allow entry {entry!r} is neither a host name nor a CIDR"):
        SandboxSettings(egress_allow=[entry])


def test_the_allowed_images_are_read_from_a_json_array(monkeypatch: pytest.MonkeyPatch) -> None:
    images = ["registry.example/base@sha256:" + "a" * 64, "registry.example/tools:1"]
    monkeypatch.setenv("TAI_SANDBOX_IMAGES", json.dumps(images))
    assert SandboxSettings().images == images


def test_the_allowed_images_default_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_SANDBOX_IMAGES", raising=False)
    assert SandboxSettings().images == []


def test_an_empty_allowed_image_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_SANDBOX_IMAGES", json.dumps(["registry.example/tools:1", ""]))
    with pytest.raises(ValidationError, match=r"images\.1"):
        SandboxSettings()


def test_the_networks_settings_default_to_none_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_SANDBOX_INTERNAL_CIDRS", raising=False)
    assert SandboxSettings().internal_cidrs == []


@pytest.mark.parametrize(
    ("value", "cidrs"),
    [
        ("", []),
        ("10.0.0.0/8", ["10.0.0.0/8"]),
        ("10.0.0.0/8, 2001:db8::/32,192.0.2.1", ["10.0.0.0/8", "2001:db8::/32", "192.0.2.1"]),
    ],
)
def test_the_internal_cidrs_are_read_from_one_comma_separated_value(
    monkeypatch: pytest.MonkeyPatch, value: str, cidrs: list[str]
) -> None:
    monkeypatch.setenv("TAI_SANDBOX_INTERNAL_CIDRS", value)
    assert SandboxSettings().internal_cidrs == cidrs


@pytest.mark.parametrize(
    ("value", "entry"), [("10.0.0.0/33", "10.0.0.0/33"), ("10.0.0.0/8,", ""), ("example.com", "example.com")]
)
def test_an_internal_cidrs_entry_that_is_no_cidr_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: str, entry: str
) -> None:
    monkeypatch.setenv("TAI_SANDBOX_INTERNAL_CIDRS", value)
    with pytest.raises(ValidationError, match=f"internal_cidrs entry {entry!r} is not a CIDR"):
        SandboxSettings()


def test_the_prepare_poll_is_two_seconds_and_never_none() -> None:
    assert SandboxSettings().prepare_poll_seconds == 2
    with pytest.raises(ValidationError):
        SandboxSettings(prepare_poll_seconds=0)


def test_the_ledger_s_address_alone_takes_a_respawn() -> None:
    classes = {name: field.reload_class for name, field in registered_fields("SandboxSettings").items()}

    assert classes.pop("redis_url") == "recycle"
    assert classes.pop("key_prefix") == "excluded"
    assert set(classes.values()) == {"hot"}


def test_the_ledger_s_keys_are_under_the_sandbox_s_own_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_SANDBOX_KEY_PREFIX", raising=False)
    assert SandboxSettings().key_prefix == "tai42:sandbox:"


def test_the_ledger_s_address_falls_back_to_the_shared_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_SANDBOX_REDIS_URL", raising=False)
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://shared:6379/0")
    assert SandboxSettings().redis_url == "redis://shared:6379/0"
