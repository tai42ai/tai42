"""Tests for the item-kind vocabulary and the kind->manifest binding table
(``PluginItemKind`` / ``KIND_MANIFEST_BINDINGS`` / ``ManifestBinding`` / ``DATA_BLOCK_BY_KIND``)."""

from __future__ import annotations

import pytest


def test_kind_enum_has_the_seventeen_kinds():
    from tai42_contract.plugins import PluginItemKind

    assert {k.value for k in PluginItemKind} == {
        "tool",
        "agent",
        "agent-kind",
        "extension",
        "channel",
        "backend",
        "storage",
        "monitoring",
        "webhook-verifier",
        "config",
        "identity",
        "studio-plugin",
        "router",
        "middleware",
        "mcp-server",
        "sandbox",
        "skill",
    }


def test_mcp_server_binds_to_the_mcp_entry_mode():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, ManifestBinding, PluginItemKind

    assert KIND_MANIFEST_BINDINGS[PluginItemKind.MCP_SERVER] == ManifestBinding(
        field="mcp", mode="mcp_entry", payload="data"
    )


def test_every_kind_has_a_payload():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS

    # Every binding names its payload axis, so a future kind added without one
    # fails here rather than defaulting silently.
    for kind, binding in KIND_MANIFEST_BINDINGS.items():
        assert binding.payload in ("module", "data"), kind


def test_data_payload_iff_data_mode():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS

    # The payload axis and the data modes are one fact: a binding carries
    # ``data`` exactly when its mode is one of the declarative-block modes.
    for kind, binding in KIND_MANIFEST_BINDINGS.items():
        assert (binding.payload == "data") == (binding.mode in ("mcp_entry", "skill_entry")), kind


def test_data_kinds_are_the_data_payload_bindings():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, PluginItemKind, data_kinds

    assert data_kinds() == {PluginItemKind.MCP_SERVER, PluginItemKind.SKILL}
    assert data_kinds() == {kind for kind, binding in KIND_MANIFEST_BINDINGS.items() if binding.payload == "data"}


def test_data_block_by_kind_keys_are_exactly_the_data_kinds():
    from tai42_contract.plugins import DATA_BLOCK_BY_KIND, PluginItemKind, data_kinds

    assert set(DATA_BLOCK_BY_KIND) == data_kinds()
    assert DATA_BLOCK_BY_KIND[PluginItemKind.MCP_SERVER] == "mcp"
    assert DATA_BLOCK_BY_KIND[PluginItemKind.SKILL] == "skill"


def test_a_skill_item_is_an_infrastructure_data_item_of_the_skills_section():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, KIND_MARKS, KindMark, ManifestBinding, PluginItemKind

    assert PluginItemKind("skill") is PluginItemKind.SKILL
    assert KIND_MANIFEST_BINDINGS[PluginItemKind.SKILL] == ManifestBinding(
        field="skills", mode="skill_entry", payload="data"
    )
    assert KIND_MARKS[PluginItemKind.SKILL] is KindMark.INFRASTRUCTURE


def test_bindings_cover_every_kind_exactly():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, PluginItemKind

    # Completeness pin: every kind — including ``router`` and ``middleware`` —
    # has a binding, so a future member added without one fails here rather than
    # at a skeleton install.
    assert set(KIND_MANIFEST_BINDINGS) == set(PluginItemKind)


def test_router_and_middleware_bind_to_module_lists():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, ManifestBinding, PluginItemKind

    assert KIND_MANIFEST_BINDINGS[PluginItemKind.ROUTER] == ManifestBinding(
        field="routers_modules", mode="module_list", payload="module"
    )
    assert KIND_MANIFEST_BINDINGS[PluginItemKind.MIDDLEWARE] == ManifestBinding(
        field="middlewares_modules", mode="module_list", payload="module"
    )


def test_binding_fields_are_real_manifest_fields():
    from tai42_contract.manifest import Manifest
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS

    # Every manifest-wired binding names an actual Manifest field, so the
    # installer can never patch a field the manifest model would reject.
    manifest_fields = set(Manifest.model_fields)
    for kind, binding in KIND_MANIFEST_BINDINGS.items():
        if binding.field is not None:
            assert binding.field in manifest_fields, f"{kind}: {binding.field}"


def test_binding_mode_matches_manifest_field_cardinality():
    from typing import get_origin

    from tai42_contract.manifest import Manifest
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS

    # A scalar mode must target a non-list Manifest field (a single-module slot
    # like ``str | None``); every list/row mode must target a list-typed field.
    # This guards the binding table against a mode/field cardinality mismatch
    # that would make an installer append to a scalar or overwrite a list.
    scalar_modes = {"scalar_module"}
    list_modes = {"config_row", "module_list", "package_list", "mcp_entry", "skill_entry"}
    for kind, binding in KIND_MANIFEST_BINDINGS.items():
        if binding.field is None:
            continue
        annotation = Manifest.model_fields[binding.field].annotation
        is_list_field = get_origin(annotation) is list
        if binding.mode in scalar_modes:
            assert not is_list_field, f"{kind}: scalar mode targets list field {binding.field}"
        elif binding.mode in list_modes:
            assert is_list_field, f"{kind}: list mode targets non-list field {binding.field}"
        else:  # pragma: no cover - a new mode must be classified here
            raise AssertionError(f"{kind}: unclassified mode {binding.mode!r}")


def test_binding_field_none_iff_env_selected():
    from tai42_contract.plugins import ManifestBinding

    with pytest.raises(ValueError, match="env_selected"):
        ManifestBinding(field=None, mode="module_list", payload="module")
    with pytest.raises(ValueError, match="env_selected"):
        ManifestBinding(field="tools", mode="env_selected", payload="module")
    assert ManifestBinding(field=None, mode="env_selected", payload="module").field is None


def test_binding_payload_must_match_mode():
    from tai42_contract.plugins import ManifestBinding

    with pytest.raises(ValueError, match="payload must be 'data'"):
        ManifestBinding(field="mcp", mode="mcp_entry", payload="module")
    with pytest.raises(ValueError, match="payload must be 'data'"):
        ManifestBinding(field="tools", mode="config_row", payload="data")
    with pytest.raises(ValueError, match="payload must be 'data'"):
        ManifestBinding(field="skills", mode="skill_entry", payload="module")


def test_every_kind_carries_one_mark():
    from tai42_contract.plugins import KIND_MARKS, KindMark, PluginItemKind

    assert set(KIND_MARKS) == set(PluginItemKind)
    assert {kind for kind, mark in KIND_MARKS.items() if mark is KindMark.CAPABILITY} == {
        PluginItemKind.TOOL,
        PluginItemKind.AGENT,
        PluginItemKind.AGENT_KIND,
        PluginItemKind.CHANNEL,
        PluginItemKind.MCP_SERVER,
    }


def test_a_kind_without_a_mark_fails_the_table_validation():
    from tai42_contract.plugins import KIND_MARKS, PluginItemKind, mark_table

    marks = {kind: mark for kind, mark in KIND_MARKS.items() if kind is not PluginItemKind.SANDBOX}

    with pytest.raises(ValueError, match=r"^item kinds without a mark: sandbox$"):
        mark_table(marks)


def test_the_mark_table_is_read_only():
    from tai42_contract.plugins import KIND_MARKS, KindMark, PluginItemKind

    with pytest.raises(TypeError):
        KIND_MARKS[PluginItemKind.TOOL] = KindMark.INFRASTRUCTURE  # pyright: ignore[reportIndexIssue]


def test_a_channel_connector_is_many_and_every_other_kind_one():
    from tai42_contract.plugins import PluginItemKind, connector_cardinality

    assert connector_cardinality(PluginItemKind.CHANNEL) == "many"
    for kind in PluginItemKind:
        if kind is not PluginItemKind.CHANNEL:
            assert connector_cardinality(kind) == "one", kind


def test_an_agent_kind_item_is_a_row_of_the_agents_section():
    from tai42_contract.plugins import KIND_MANIFEST_BINDINGS, KIND_MARKS, KindMark, ManifestBinding, PluginItemKind

    assert PluginItemKind("agent-kind") is PluginItemKind.AGENT_KIND
    assert KIND_MANIFEST_BINDINGS[PluginItemKind.AGENT_KIND] == ManifestBinding(
        field="agents", mode="config_row", payload="module"
    )
    assert KIND_MARKS[PluginItemKind.AGENT_KIND] is KindMark.CAPABILITY
