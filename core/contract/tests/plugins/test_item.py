"""Tests for ``PluginItem`` — the item fields (name/module/description/tags/group) and the
table-driven shape-by-kind rules (module vs data-block, connector/mcp-server, foreign blocks)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest


def _spec_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "spec_version": 1,
        "namespace": "tai42",
        "name": "toolbox",
        "display_name": "TAI Toolbox",
        "package": "tai42-toolbox",
        "version": "0.1.0",
        "description": "Generic tools and tool extensions.",
        "icon": "assets/toolbox.svg",
        "license": "Apache-2.0",
        "repository": "https://github.com/tai42ai/tai42/tree/main/plugins/toolbox",
        "contract": ">=0.1,<0.2",
        "categories": ["utilities"],
        "tags": ["uuid", "http"],
        "permissions": {"network": True},
        "provides": [
            {
                "kind": "tool",
                "name": "generate_uuid",
                "module": "tai42_toolbox.tools.generate_uuid",
                "description": "Generate a random UUID.",
                "tags": ["uuid"],
            }
        ],
    }
    base.update(overrides)
    return base


def _mcp_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": "mcp-server",
        "name": "postgres_mcp",
        "mcp": {"url": "https://mcp.example.com"},
        "description": "A hosted MCP server.",
    }
    item.update(overrides)
    return item


def test_item_kind_must_be_known():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError):
        PluginItem.model_validate({"kind": "gizmo", "name": "x", "module": "a.b", "description": "d"})


def test_item_module_must_be_a_dotted_import_path():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    ok = PluginItem(kind=PluginItemKind.TOOL, name="x", module="pkg.sub.mod", description="d")
    assert ok.module == "pkg.sub.mod"
    for bad in ("pkg..mod", ".pkg", "pkg.", "pkg-name", "1pkg"):
        with pytest.raises(ValidationError, match="import path"):
            PluginItem(kind=PluginItemKind.TOOL, name="x", module=bad, description="d")


def test_item_name_must_be_a_registration_slug():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="item name"):
        PluginItem(kind=PluginItemKind.TOOL, name="Bad Name", module="a.b", description="d")


def test_item_description_must_be_a_non_empty_single_line():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="single line"):
        PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", description="two\nlines")


def test_item_tags_are_bounded():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="at most 10"):
        PluginItem(
            kind=PluginItemKind.TOOL,
            name="x",
            module="a.b",
            description="d",
            tags=[f"t{i}" for i in range(11)],
        )


def test_item_group_is_optional_and_defaults_to_none():
    from tai42_contract.plugins import PluginItem, PluginItemKind

    # A standalone item declares no family: the field is absent (base kwargs omit
    # it) and also accepts an explicit None.
    item = PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", description="d")
    assert item.group is None
    assert PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", description="d", group=None).group is None


@pytest.mark.parametrize("value", ["core", "web-tools", "group_1", "0"])
def test_item_group_accepts_tag_shaped_labels(value: str):
    from tai42_contract.plugins import PluginItem, PluginItemKind

    item = PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", description="d", group=value)
    assert item.group == value


def test_item_group_rejects_malformed_labels():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    for bad in ("Core", "-lead", "with space", "core\n", "co\nre", ""):
        with pytest.raises(ValidationError, match="group"):
            PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", description="d", group=bad)


def test_provides_accepts_shared_cross_kind_and_single_member_groups():
    from tai42_contract.plugins import PluginSpec

    # Two items may share one group, a group may span kinds, and a group may have
    # a single member — every arrangement is legal structural self-description.
    provides = [
        {
            "kind": "tool",
            "name": "generate_uuid",
            "module": "tai42_toolbox.tools.generate_uuid",
            "description": "Generate a random UUID.",
            "group": "core",
        },
        {
            "kind": "tool",
            "name": "parse_uuid",
            "module": "tai42_toolbox.tools.parse_uuid",
            "description": "Parse a UUID.",
            "group": "core",
        },
        {
            "kind": "extension",
            "name": "uuid_format",
            "module": "tai42_toolbox.extensions.uuid_format",
            "description": "Format the UUID tools' results.",
            "group": "core",
        },
        {
            "kind": "tool",
            "name": "flip_coin",
            "module": "tai42_toolbox.tools.flip_coin",
            "description": "Flip a coin.",
            "group": "random",
        },
    ]
    spec = PluginSpec(**_spec_kwargs(provides=provides))
    groups = [item.group for item in spec.provides]
    assert groups == ["core", "core", "core", "random"]


def test_plugin_item_rejects_unknown_key():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    # PluginItem is extra='forbid': a stray key is a loud reject, not ignored.
    with pytest.raises(ValidationError, match="weight"):
        PluginItem.model_validate(
            {
                "kind": PluginItemKind.TOOL,
                "name": "x",
                "module": "a.b",
                "description": "d",
                "weight": 3,
            }
        )


def test_item_name_and_module_reject_newlines():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    for bad in ("generate_uuid\n", "gen\nerate"):
        with pytest.raises(ValidationError, match="item name"):
            PluginItem(kind=PluginItemKind.TOOL, name=bad, module="a.b", description="d")
    for bad in ("a.b\n", "a\n.b"):
        with pytest.raises(ValidationError, match="import path"):
            PluginItem(kind=PluginItemKind.TOOL, name="x", module=bad, description="d")


def test_item_tags_reject_newlines():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    for bad in ("uuid\n", "uu\nid"):
        with pytest.raises(ValidationError, match="tag"):
            PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", description="d", tags=[bad])


def _skill_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": "skill",
        "name": "release_notes",
        "skill": {"path": "skills/release_notes"},
        "description": "Writes release notes from a change list.",
    }
    item.update(overrides)
    return item


def test_a_skill_item_takes_its_skill_block_and_no_module():
    from tai42_contract.plugins import PluginItem, PluginItemKind, SkillBlock

    item = PluginItem(**_skill_item())

    assert item.kind is PluginItemKind.SKILL
    assert item.module is None
    assert item.skill == SkillBlock(path="skills/release_notes")


def test_a_skill_item_with_a_module_is_refused():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError, match="kind 'skill' must not set 'module'"):
        PluginItem(**_skill_item(module="pkg.mod"))


def test_a_skill_item_without_its_skill_block_is_refused():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    item = _skill_item()
    del item["skill"]
    with pytest.raises(ValidationError, match="kind 'skill' requires 'skill'"):
        PluginItem(**item)


def test_a_skill_item_with_an_mcp_block_is_refused():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError, match="kind 'skill' must not set 'mcp'"):
        PluginItem(**_skill_item(mcp={"url": "https://mcp.example.com"}))


def test_a_module_item_with_a_skill_block_is_refused():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="kind 'tool' must not set 'skill'"):
        PluginItem.model_validate(
            {
                "kind": PluginItemKind.TOOL,
                "name": "x",
                "module": "a.b",
                "skill": {"path": "skills/x"},
                "description": "d",
            }
        )


def test_an_mcp_server_item_with_a_skill_block_is_refused():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError, match="kind 'mcp-server' must not set 'skill'"):
        PluginItem(**_mcp_item(skill={"path": "skills/x"}))


@pytest.mark.parametrize("path", ["skills", "skills/release_notes", "data/skills.d/notes"])
def test_a_skill_path_is_a_package_relative_directory(path: str):
    from tai42_contract.plugins import PluginItem

    item = PluginItem(**_skill_item(skill={"path": path}))

    assert item.skill is not None
    assert item.skill.path == path


@pytest.mark.parametrize("path", ["/abs/skills", "skills/", "skills\\notes", "c:/skills", ""])
def test_a_skill_path_that_is_no_package_relative_directory_is_refused(path: str):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    expected = (
        f"skill path {path!r} must be a package-relative POSIX directory path "
        "(no leading '/', no trailing '/', no drive, no backslash)"
    )
    with pytest.raises(ValidationError) as caught:
        PluginItem(**_skill_item(skill={"path": path}))
    assert expected in str(caught.value)


@pytest.mark.parametrize("path", ["../skills", "skills/../secret"])
def test_a_skill_path_with_a_parent_segment_is_refused(path: str):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError) as caught:
        PluginItem(**_skill_item(skill={"path": path}))
    assert f"skill path {path!r} must not contain a '..' segment" in str(caught.value)


def test_a_skill_block_refuses_an_unknown_key():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError, match="extra"):
        PluginItem(**_skill_item(skill={"path": "skills/x", "entry": "SKILL.md"}))


def test_mcp_server_item_takes_mcp_and_no_module():
    from tai42_contract.manifest import MCPConfig
    from tai42_contract.plugins import PluginItem, PluginItemKind

    item = PluginItem(**_mcp_item())
    assert item.kind is PluginItemKind.MCP_SERVER
    assert item.module is None
    assert isinstance(item.mcp, MCPConfig)
    assert item.mcp.url == "https://mcp.example.com"


def test_mcp_server_item_rejects_module():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError, match="must not set 'module'"):
        PluginItem(**_mcp_item(module="pkg.mod"))


def test_mcp_server_item_requires_mcp():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    item = _mcp_item()
    del item["mcp"]
    with pytest.raises(ValidationError, match="requires 'mcp'"):
        PluginItem(**item)


def test_mcp_server_item_requires_a_transport():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    # An mcp-server with an empty/transportless mcp (url/uds/command all None) is
    # an unusable shell — MCPConfig permits zero-transport only for runtime
    # mutate-later entries, so a static spec is rejected loudly at the plugin
    # boundary rather than surfacing late at spawn.
    with pytest.raises(ValidationError, match="must declare a transport"):
        PluginItem(**_mcp_item(mcp={}))


def test_non_mcp_item_requires_module():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="requires 'module'"):
        PluginItem(kind=PluginItemKind.TOOL, name="x", description="d")


def test_non_mcp_item_rejects_mcp():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="must not set 'mcp'"):
        PluginItem.model_validate(
            {
                "kind": PluginItemKind.TOOL,
                "name": "x",
                "module": "a.b",
                "mcp": {"url": "https://mcp.example.com"},
                "description": "d",
            }
        )


def test_an_mcp_server_item_ships_a_connector_and_serves_its_sub_services(
    connector_block: Callable[..., dict[str, Any]],
):
    from tai42_contract.connectors.providers import ConnectorDescriptor
    from tai42_contract.plugins import PluginItem

    item = PluginItem(**_mcp_item(mcp=None, connector=connector_block()))
    assert isinstance(item.connector, ConnectorDescriptor)
    assert item.mcp is None


def test_an_mcp_server_item_serving_its_connector_takes_no_mcp_block(connector_block: Callable[..., dict[str, Any]]):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError, match="serves them and must not set 'mcp'"):
        PluginItem(**_mcp_item(connector=connector_block()))


def test_an_mcp_server_item_with_a_connector_of_no_sub_service_keeps_its_server(
    connector_block: Callable[..., dict[str, Any]],
):
    from tai42_contract.plugins import PluginItem

    block = connector_block(ways=[{"id": "token", "label": "Token", "credential": {"kind": "form"}}], sub_services={})
    item = PluginItem(**_mcp_item(connector=block))
    assert item.mcp is not None


def test_a_tool_item_ships_or_uses_a_connector(connector_block: Callable[..., dict[str, Any]]):
    from tai42_contract.plugins import PluginItem, PluginItemKind

    shipped = PluginItem.model_validate(
        {"kind": PluginItemKind.TOOL, "name": "x", "module": "a.b", "connector": connector_block(), "description": "d"}
    )
    assert shipped.connector is not None
    used = PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", uses_connector="acme", description="d")
    assert used.uses_connector == "acme"


def test_an_item_declares_one_connector(connector_block: Callable[..., dict[str, Any]]):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(
        ValidationError, match="plugin item x: ships a connector and uses one; an item declares one connector"
    ):
        PluginItem.model_validate(
            {
                "kind": PluginItemKind.TOOL,
                "name": "x",
                "module": "a.b",
                "connector": connector_block(),
                "uses_connector": "other",
                "description": "d",
            }
        )


_INFRASTRUCTURE_KINDS = (
    "sandbox",
    "backend",
    "storage",
    "identity",
    "monitoring",
    "webhook-verifier",
    "config",
    "router",
    "middleware",
    "extension",
    "studio-plugin",
    "skill",
)


def _infrastructure_item(kind: str, **overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"kind": kind, "name": "x", "description": "d"}
    if kind == "skill":
        item["skill"] = {"path": "skills/x"}
    else:
        item["module"] = "a.b"
    if kind == "router":
        item["routes"] = {"base": "relay", "paths": [{"path": "/x", "methods": ["GET"], "public": True}]}
    item.update(overrides)
    return item


@pytest.mark.parametrize("kind", _INFRASTRUCTURE_KINDS)
def test_an_infrastructure_kind_carries_no_connector_in_either_form(
    kind: str, connector_block: Callable[..., dict[str, Any]]
):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    refusal = f"plugin item x: kind '{kind}' is infrastructure and carries no connector"
    with pytest.raises(ValidationError, match=refusal):
        PluginItem.model_validate(_infrastructure_item(kind, connector=connector_block()))
    with pytest.raises(ValidationError, match=refusal):
        PluginItem.model_validate(_infrastructure_item(kind, uses_connector="acme"))


def test_a_capability_kind_ships_a_connector(connector_block: Callable[..., dict[str, Any]]):
    from tai42_contract.plugins import PluginItem, PluginItemKind

    item = PluginItem.model_validate(
        {"kind": "tool", "name": "x", "module": "a.b", "connector": connector_block(), "description": "d"}
    )
    assert item.kind is PluginItemKind.TOOL
    assert item.connector is not None


def test_uses_connector_is_a_slug():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="uses_connector"):
        PluginItem(kind=PluginItemKind.TOOL, name="x", module="a.b", uses_connector="Acme", description="d")


def test_a_connector_with_no_way_or_a_way_twice_is_refused_naming_the_item(
    connector_block: Callable[..., dict[str, Any]],
):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="plugin item x: connector acme declares no way"):
        PluginItem.model_validate(
            {"kind": "tool", "name": "x", "module": "a.b", "connector": connector_block(ways=[]), "description": "d"}
        )
    form = {"id": "token", "label": "Token", "credential": {"kind": "form"}}
    with pytest.raises(ValidationError, match="plugin item x: connector acme declares way token twice"):
        PluginItem.model_validate(
            {
                "kind": PluginItemKind.TOOL,
                "name": "x",
                "module": "a.b",
                "connector": connector_block(ways=[form, form], sub_services={}),
                "description": "d",
            }
        )


def test_a_way_s_setting_is_one_the_item_declares(connector_block: Callable[..., dict[str, Any]]):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    way = {"id": "token", "label": "Token", "credential": {"kind": "form"}, "setting": "ACME_TOKEN_WAY"}
    item = {
        "kind": "tool",
        "name": "x",
        "module": "a.b",
        "connector": connector_block(ways=[way], sub_services={}),
        "description": "d",
    }
    with pytest.raises(
        ValidationError,
        match="plugin item x: connector acme way token names setting ACME_TOKEN_WAY, which the item does not declare",
    ):
        PluginItem.model_validate(item)
    declared = PluginItem.model_validate({**item, "settings": [{"key": "ACME_TOKEN_WAY"}]})
    assert declared.connector is not None
    assert declared.connector.ways[0].setting == "ACME_TOKEN_WAY"


def test_a_secret_setting_states_what_it_stands_for():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(
        ValidationError,
        match=(
            "plugin item x: secret setting SIGNING_KEY stands for nothing declared; a value that describes the "
            "deployment is marked stands_for: deployment, an account's value is a connector field"
        ),
    ):
        PluginItem.model_validate(
            {
                "kind": PluginItemKind.CHANNEL,
                "name": "x",
                "module": "a.b",
                "settings": [{"key": "SIGNING_KEY", "secret": True}],
                "description": "d",
            }
        )
    item = PluginItem.model_validate(
        {
            "kind": PluginItemKind.CHANNEL,
            "name": "x",
            "module": "a.b",
            "settings": [{"key": "SIGNING_KEY", "secret": True, "stands_for": "deployment"}],
            "description": "d",
        }
    )
    assert item.settings[0].stands_for == "deployment"
    plain = PluginItem.model_validate(
        {"kind": "tool", "name": "x", "module": "a.b", "settings": [{"key": "REGION"}], "description": "d"}
    )
    assert not plain.settings[0].secret


def test_a_setting_is_declared_once():
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem, PluginItemKind

    with pytest.raises(ValidationError, match="a setting is declared twice"):
        PluginItem.model_validate(
            {
                "kind": PluginItemKind.TOOL,
                "name": "x",
                "module": "a.b",
                "settings": [{"key": "REGION"}, {"key": "REGION"}],
                "description": "d",
            }
        )


def test_an_agent_kind_item_shipping_a_connector_declares_its_signin_fallback_setting(
    connector_block: Callable[..., dict[str, Any]],
):
    from tai42_contract.plugins import PluginItem, PluginItemKind

    item = PluginItem.model_validate(
        {
            "kind": "agent-kind",
            "name": "x",
            "module": "a.b",
            "connector": connector_block(),
            "signin_fallback_setting": "FALLBACK_KEY",
            "description": "d",
        }
    )
    assert item.signin_fallback_setting == "FALLBACK_KEY"
    unsigned = PluginItem(kind=PluginItemKind.AGENT_KIND, name="x", module="a.b", description="d")
    assert unsigned.signin_fallback_setting is None


_SIGNIN_FALLBACK_REFUSAL = (
    "plugin item x: signin_fallback_setting FALLBACK_KEY, which only an agent-kind item shipping a connector declares"
)


@pytest.mark.parametrize(
    ("kind", "connector_form"),
    [
        pytest.param("tool", "connector", id="another-kind-shipping-a-connector"),
        pytest.param("agent-kind", None, id="agent-kind-with-no-connector"),
        pytest.param("agent-kind", "uses_connector", id="agent-kind-using-a-connector"),
    ],
)
def test_a_signin_fallback_setting_off_an_agent_kind_item_shipping_a_connector_is_refused(
    connector_block: Callable[..., dict[str, Any]], kind: str, connector_form: str | None
):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    item: dict[str, Any] = {
        "kind": kind,
        "name": "x",
        "module": "a.b",
        "signin_fallback_setting": "FALLBACK_KEY",
        "description": "d",
    }
    if connector_form == "connector":
        item["connector"] = connector_block()
    elif connector_form == "uses_connector":
        item["uses_connector"] = "acme"
    with pytest.raises(ValidationError, match=_SIGNIN_FALLBACK_REFUSAL):
        PluginItem.model_validate(item)


def test_a_signin_fallback_setting_is_a_non_empty_key(connector_block: Callable[..., dict[str, Any]]):
    from pydantic import ValidationError

    from tai42_contract.plugins import PluginItem

    with pytest.raises(ValidationError, match="signin_fallback_setting"):
        PluginItem.model_validate(
            {
                "kind": "agent-kind",
                "name": "x",
                "module": "a.b",
                "connector": connector_block(),
                "signin_fallback_setting": "",
                "description": "d",
            }
        )
