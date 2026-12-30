"""tai-plugin.yml: the shipped plugin spec validates and stays in sync."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import yaml
from tai42_contract.plugins import PluginSpec

from tai42_channel_slack.connection import BOT_TOKEN_FIELD, BOT_USER_ID_DETAIL, CONNECTOR_ID
from tai42_channel_slack.settings import SlackSettings

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROOT_SPEC = _REPO_ROOT / "tai-plugin.yml"
_PACKAGED_SPEC = _REPO_ROOT / "src" / "tai42_channel_slack" / "tai-plugin.yml"


def _spec() -> PluginSpec:
    return PluginSpec.model_validate(yaml.safe_load(_ROOT_SPEC.read_text(encoding="utf-8")))


def test_plugin_spec_validates_and_names_this_listing():
    spec = _spec()
    assert spec.ref == "tai42/channel-slack"
    for item in spec.provides:
        if item.module is not None:
            assert importlib.util.find_spec(item.module) is not None, (
                f"provides[{item.name}] points at unimportable module {item.module!r}"
            )


def test_the_item_declares_the_workspace_bots_connector():
    spec = _spec()
    (item,) = spec.provides
    connector = item.connector
    assert connector is not None
    assert spec.display_name == "Slack bot"
    assert (connector.id, connector.cardinality) == (CONNECTOR_ID, "many")
    assert (connector.noun.one, connector.noun.many) == ("bot", "bots")
    assert {label.key: label.label for label in connector.details_labels} == {
        BOT_USER_ID_DETAIL: "Bot user id",
        "team_name": "Workspace",
    }
    (way,) = connector.ways
    assert (way.id, way.label, way.credential.kind) == ("paste", "Enter the values yourself", "form")
    (field,) = way.credential.fields
    assert (field.key, field.label, field.target) == (BOT_TOKEN_FIELD, "Bot token", "env")
    assert field.required
    assert field.secret


def test_the_items_settings_hold_no_accounts_value():
    (item,) = _spec().provides
    prefix = "CHANNEL_SLACK_"
    declared = {setting.key.removeprefix(prefix).lower(): setting for setting in item.settings}
    assert declared.keys() == SlackSettings.model_fields.keys()
    assert [key for key, setting in declared.items() if setting.secret] == ["signing_secret"]
    assert declared["signing_secret"].stands_for == "deployment"


def test_plugin_spec_matches_the_project_metadata():
    project = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    spec = _spec()
    assert spec.package == project["name"]
    assert spec.version == project["version"]
    assert spec.description == project["description"]


def test_packaged_copy_is_identical_to_the_root_spec():
    assert _PACKAGED_SPEC.read_bytes() == _ROOT_SPEC.read_bytes()


def test_pyproject_ships_the_spec_in_package_data():
    setuptools_cfg = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]
    package_data = setuptools_cfg["package-data"]
    shipping = [key for key, patterns in package_data.items() if "tai-plugin.yml" in patterns]
    assert shipping == ["tai42_channel_slack"], (
        "tai-plugin.yml must be declared under exactly the tai42_channel_slack "
        "package-data key; a wrong or missing package name would silently omit "
        "the plugin spec from the built wheel"
    )


def test_pyproject_ships_the_docs_tree_as_package_data():
    package_data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"][
        "package-data"
    ]
    assert "docs/*" in package_data["tai42_channel_slack"], (
        "the in-package docs/ tree must ship via the 'docs/*' glob on the "
        "'tai42_channel_slack' [tool.setuptools.package-data] key, or the wheel omits docs/index.mdx"
    )
