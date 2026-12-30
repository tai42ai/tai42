"""tai-plugin.yml: the shipped plugin spec validates and stays in sync."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import yaml
from tai42_contract.plugins import PluginSpec

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROOT_SPEC = _REPO_ROOT / "tai-plugin.yml"
_PACKAGED_SPEC = _REPO_ROOT / "src" / "tai42_channel_telegram" / "tai-plugin.yml"


def _spec() -> PluginSpec:
    return PluginSpec.model_validate(yaml.safe_load(_ROOT_SPEC.read_text(encoding="utf-8")))


def test_plugin_spec_validates_and_names_this_listing():
    spec = _spec()
    assert spec.ref == "tai42/channel-telegram"
    for item in spec.provides:
        if item.module is not None:
            assert importlib.util.find_spec(item.module) is not None, (
                f"provides entry {item.name!r} declares an unimportable module {item.module!r}"
            )


def test_plugin_spec_matches_the_project_metadata():
    project = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    spec = _spec()
    assert spec.package == project["name"]
    assert spec.version == project["version"]
    assert spec.description == project["description"]


def test_pyproject_ships_the_spec_as_package_data():
    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = pyproject["tool"]["setuptools"]["package-data"]
    owning = [key for key, files in package_data.items() if "tai-plugin.yml" in files]
    assert owning == ["tai42_channel_telegram"], (
        "exactly one package-data entry must ship tai-plugin.yml; the wheel omits the spec otherwise"
    )


def test_packaged_copy_is_identical_to_the_root_spec():
    assert _PACKAGED_SPEC.read_bytes() == _ROOT_SPEC.read_bytes()


def test_pyproject_ships_the_docs_tree_as_package_data():
    package_data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"][
        "package-data"
    ]
    assert "docs/*" in package_data["tai42_channel_telegram"], (
        "the in-package docs/ tree must ship via the 'docs/*' glob on the "
        "'tai42_channel_telegram' [tool.setuptools.package-data] key, or the wheel omits docs/index.mdx"
    )


def test_the_channel_item_declares_the_bot_connector_and_its_two_ways():
    (item,) = _spec().provides
    connector = item.connector
    assert connector is not None
    assert connector.id == "telegram"
    assert connector.cardinality == "many"
    assert (connector.noun.one, connector.noun.many) == ("bot", "bots")
    assert [(label.key, label.label) for label in connector.details_labels] == [("username", "Username")]
    signup, paste = connector.ways
    assert (signup.id, signup.label, signup.credential.kind) == ("signup", "Create a bot here", "external")
    assert (signup.page, signup.setting) == ("/signup", "CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN")
    assert (paste.id, paste.label, paste.credential.kind) == ("paste", "Enter the values yourself", "form")
    (token,) = paste.credential.fields
    assert (token.key, token.label, token.target) == ("bot_token", "Bot token", "env")
    assert token.required
    assert token.secret


def test_the_channel_item_declares_the_deployments_secrets():
    (item,) = _spec().provides
    assert {(setting.key, setting.secret, setting.stands_for) for setting in item.settings} == {
        ("CHANNEL_TELEGRAM_WEBHOOK_SECRET", True, "deployment"),
        ("CHANNEL_TELEGRAM_MANAGER_BOT_TOKEN", True, "deployment"),
    }


def test_the_channel_item_declares_its_public_routes():
    (item,) = _spec().provides
    assert item.routes is not None
    assert item.routes.base == "channels/telegram"
    assert [(row.path, row.methods, row.public) for row in item.routes.paths] == [
        ("/inbound/{bot_id}", ["POST"], True),
        ("/signup", ["GET"], True),
        ("/signup/status/{ticket}", ["GET"], True),
        ("/manager", ["POST"], True),
    ]
