"""Non-validator real-logic tests — the concrete behavior the contract carries
beyond field/model validation: the preset-name law, the ``ConnectionRecord``
serialization helper, the
``TaiMCPConfig`` transport properties, the storage-root guard, and the
behavioral error/enum members.

ABC abstract-method bodies (``raise NotImplementedError`` / ``...`` stubs) are
contract scaffolding, not logic, and are intentionally not exercised.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal

import pydantic
import pytest

from tai42_contract.connectors.models import ConnectionRecord, ConnectorRef
from tai42_contract.extensions import ExtensionKind
from tai42_contract.extensions.kinds import ExtensionFactory
from tai42_contract.manifest import Manifest, MCPConfig, TaiMCPConfig
from tai42_contract.presets import PRESET_NAME_PATTERN, PresetSpec
from tai42_contract.storage import assert_not_root
from tai42_contract.tools import TOOL_NAME_MAX_LEN

UUID = "12345678-1234-1234-1234-123456789abc"


# === presets — the preset-name law and the tool-name bound ================


@pytest.mark.parametrize("name", ["a/b", "", "a b", "x" * (TOOL_NAME_MAX_LEN + 1)])
def test_preset_spec_refuses_a_name_outside_the_preset_name_law(name: str):
    with pytest.raises(pydantic.ValidationError, match="name"):
        PresetSpec(name=name, base_tool="example_tool")


def test_preset_spec_refuses_an_unknown_key():
    with pytest.raises(pydantic.ValidationError, match="Extra inputs are not permitted"):
        PresetSpec.model_validate({"name": "p", "base_tool": "example_tool", "fixed_kwarg": {"to": "me"}})


def test_preset_spec_accepts_a_name_at_the_tool_name_bound():
    assert PresetSpec(name="x" * TOOL_NAME_MAX_LEN, base_tool="example_tool").name == "x" * TOOL_NAME_MAX_LEN


def test_the_preset_name_pattern_bound_is_the_tool_name_bound():
    assert TOOL_NAME_MAX_LEN == 64
    assert PRESET_NAME_PATTERN.endswith(f"{{1,{TOOL_NAME_MAX_LEN}}}$")


# === connectors/models.py — ConnectionRecord helpers ========================


def _oauth_record(**overrides: Any) -> ConnectionRecord:
    base: dict[str, Any] = {
        "owner": "alice",
        "connection_id": UUID,
        "connector_id": "acme",
        "connector_display_name": "Acme",
        "way": "signin",
        "kind": "oauth",
        "account_identity": "alice@example.invalid",
        "enabled_sub_services": ["mail"],
        "access_token": "a-token",
        "refresh_token": "r-token",
        "access_token_expires_at": datetime.now(UTC),
        "single": True,
        "created_at": datetime.now(UTC),
        "credential_written_at": datetime.now(UTC),
    }
    base.update(overrides)
    return ConnectionRecord(**base)


def _noauth_record(**overrides: Any) -> ConnectionRecord:
    base: dict[str, Any] = {
        "owner": "alice",
        "connection_id": UUID,
        "connector_id": "local",
        "connector_display_name": "Local",
        "way": "token",
        "kind": "form",
        "enabled_sub_services": ["files"],
        "config_values": {"api_key": "secret-v"},
        "single": True,
        "created_at": datetime.now(UTC),
        "credential_written_at": datetime.now(UTC),
    }
    base.update(overrides)
    return ConnectionRecord(**base)


def test_to_sealed_json_exposes_oauth_token_plaintext():
    rec = _oauth_record()
    data = json.loads(rec.to_sealed_json())
    assert data["access_token"] == "a-token"
    assert data["refresh_token"] == "r-token"
    # oauth carries no config_values.
    assert data["config_values"] == {}
    # the in-memory repr keeps the SecretStr redaction.
    assert "a-token" not in repr(rec)


def test_to_sealed_json_exposes_config_values_and_null_tokens():
    rec = _noauth_record()
    data = json.loads(rec.to_sealed_json())
    assert data["access_token"] is None
    assert data["refresh_token"] is None
    assert data["config_values"] == {"api_key": "secret-v"}
    assert "secret-v" not in repr(rec)


# === manifest — TaiMCPConfig.is_managed =====================================


def _ref() -> ConnectorRef:
    return ConnectorRef(connector_id="acme", sub_service="mail")


def test_taimcpconfig_is_managed_true_and_false():
    unmanaged = TaiMCPConfig(title="t", config=MCPConfig(url="https://x"))
    assert unmanaged.is_managed is False
    managed = TaiMCPConfig(title="t", config=MCPConfig(url="https://x"), managed=_ref())
    assert managed.is_managed is True


# === manifest — default_routers field =======================================


def test_default_routers_defaults_to_all():
    assert Manifest().default_routers == "all"


@pytest.mark.parametrize("value", ["all", "api", "none"])
def test_default_routers_accepts_the_three_literals(value: Literal["all", "api", "none"]):
    assert Manifest(default_routers=value).default_routers == value


@pytest.mark.parametrize("bad", ["studio", "", "ALL", 1])
def test_default_routers_rejects_anything_else(bad: Any):
    with pytest.raises(pydantic.ValidationError, match="default_routers"):
        Manifest(default_routers=bad)


def test_default_routers_survives_model_dump_round_trip():
    # A NORMAL serialized field (no exclude): it must appear in ``model_dump``
    # (so it reaches ``live_manifest``) and re-validate unchanged.
    dumped = Manifest(default_routers="none").model_dump()
    assert dumped["default_routers"] == "none"
    assert Manifest.model_validate(dumped).default_routers == "none"


def test_default_routers_is_orthogonal_to_routers_modules():
    # The opt-out coexists with an explicit extras list — they are independent:
    # ``"none"`` with a populated ``routers_modules`` is a legal manual surface.
    manifest = Manifest(default_routers="none", routers_modules=["tai42_plugin.routers.door"])
    assert manifest.default_routers == "none"
    assert manifest.routers_modules == ["tai42_plugin.routers.door"]


# === manifest — behavioral stubs raise on the bare contract model ===========


def test_manifest_behavioral_stubs_raise_not_implemented():
    # The contract ``Manifest`` carries only the signatures; the impl subclass
    # supplies the bodies. Calling one on the bare contract model must raise
    # loudly, never silently return None.
    manifest = Manifest()
    with pytest.raises(NotImplementedError, match="should_include_tool"):
        manifest.should_include_tool("name", "module")
    with pytest.raises(NotImplementedError, match="should_include_agent"):
        manifest.should_include_agent("name", "module")
    with pytest.raises(NotImplementedError, match="should_include_mcp_tool"):
        manifest.should_include_mcp_tool("name", "title")
    with pytest.raises(NotImplementedError, match="replace_mcp"):
        manifest.replace_mcp([])
    with pytest.raises(NotImplementedError, match="live_manifest"):
        _ = manifest.live_manifest
    with pytest.raises(NotImplementedError, match="find_title"):
        manifest.find_title("module")


# === storage.assert_not_root ================================================


def test_assert_not_root_accepts_real_path():
    # Returns None (no raise) for a concrete directory path.
    assert assert_not_root("some/dir") is None


@pytest.mark.parametrize("bad", ["", "/", "//", ".", "..", "/./", "./.", "/./."])
def test_assert_not_root_rejects_root_like_paths(bad: str):
    with pytest.raises(ValueError, match="Refusing to delete the storage root"):
        assert_not_root(bad)


@pytest.mark.parametrize("bad", ["a/..", "./x/../..", "../etc"])
def test_assert_not_root_rejects_paths_normalizing_to_or_above_root(bad: str):
    # Paths whose normalized form escapes to (or above) the root must be refused.
    with pytest.raises(ValueError, match="Refusing to delete the storage root"):
        assert_not_root(bad)


@pytest.mark.parametrize("ok", ["a/b", "a/../b", "....", "...", "..../a", "   ", " / ", " . ", "\t"])
def test_assert_not_root_accepts_paths_naming_a_directory(ok: str):
    # A segment the store key guard admits is a name here too, so it never names the root.
    # Internal ".." segments that still resolve to a concrete sub-path are fine.
    assert assert_not_root(ok) is None


# === extensions — ExtensionKind.multiple ====================================


def test_extension_kind_multiple_cardinality():
    assert ExtensionKind.WRAPPER.multiple is True
    assert ExtensionKind.TRANSFORMER.multiple is True
    assert ExtensionKind.BACKEND.multiple is False


def test_extension_kind_schema_properties():
    # preserves_schema: only the schema-transparent WRAPPER.
    assert ExtensionKind.WRAPPER.preserves_schema is True
    assert ExtensionKind.TRANSFORMER.preserves_schema is False
    assert ExtensionKind.BACKEND.preserves_schema is False
    # declares_schema: only TRANSFORMER owns its own composed schema — this is
    # what separates it from BACKEND, the other non-preserving kind.
    assert ExtensionKind.WRAPPER.declares_schema is False
    assert ExtensionKind.TRANSFORMER.declares_schema is True
    assert ExtensionKind.BACKEND.declares_schema is False


def test_extension_kind_preserves_output_shape():
    # OUTPUT-shape preservation, distinct from the INPUT-schema properties above:
    # a WRAPPER returns the wrapped result unchanged and a BACKEND returns the
    # same output shape via a swapped strategy, so both let a branch inherit the
    # base's output schema; a TRANSFORMER reshapes the result and must not.
    assert ExtensionKind.WRAPPER.preserves_output_shape is True
    assert ExtensionKind.TRANSFORMER.preserves_output_shape is False
    assert ExtensionKind.BACKEND.preserves_output_shape is True


def test_extension_kind_relocates_execution():
    # Only BACKEND moves the tool body to a worker process; WRAPPER and
    # TRANSFORMER execute the body in-process. The apply site keys the
    # stacking-order rule (locality-requiring extensions bind inside any
    # relocating one) off this property, never off the member.
    assert ExtensionKind.WRAPPER.relocates_execution is False
    assert ExtensionKind.TRANSFORMER.relocates_execution is False
    assert ExtensionKind.BACKEND.relocates_execution is True


def test_extension_factory_runtime_checkable():
    # ``runtime_checkable`` verifies only that ``__call__`` exists — it cannot
    # check the 3-argument shape — so a conforming factory passes isinstance.
    def factory(func: Any, name: str, description: str) -> Any:
        return func

    assert isinstance(factory, ExtensionFactory)


def test_extension_kind_is_its_string_value():
    # StrEnum: constructible from the plain string and serializes as it.
    assert ExtensionKind("wrapper") is ExtensionKind.WRAPPER
    assert ExtensionKind("transformer") is ExtensionKind.TRANSFORMER
    assert ExtensionKind("backend") is ExtensionKind.BACKEND
    assert ExtensionKind.WRAPPER == "wrapper"
    assert json.dumps({"kind": ExtensionKind.BACKEND}) == '{"kind": "backend"}'
