"""tai-plugin.yml: the shipped plugin spec validates and stays in sync."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import yaml
from tai42_contract.plugins import PluginSpec

from tai42_channel_whatsapp.connection import CONNECTOR_ID

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROOT_SPEC = _REPO_ROOT / "tai-plugin.yml"
_PACKAGED_SPEC = _REPO_ROOT / "src" / "tai42_channel_whatsapp" / "tai-plugin.yml"


def _spec() -> PluginSpec:
    return PluginSpec.model_validate(yaml.safe_load(_ROOT_SPEC.read_text(encoding="utf-8")))


def test_plugin_spec_validates_and_names_this_listing():
    spec = _spec()
    assert spec.ref == "tai42/channel-whatsapp"
    for item in spec.provides:
        if item.module is not None:
            assert importlib.util.find_spec(item.module) is not None, (
                f"provides entry {item.name!r} names module {item.module!r} which does not resolve"
            )


def test_plugin_spec_matches_the_project_metadata():
    project = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    spec = _spec()
    assert spec.package == project["name"]
    assert spec.version == project["version"]
    assert spec.description == project["description"]


def test_the_channel_declares_its_secrets_as_the_deployments():
    (channel,) = _spec().provides
    assert {setting.key: (setting.secret, setting.stands_for) for setting in channel.settings} == {
        f"CHANNEL_WHATSAPP_{name}": (True, "deployment")
        for name in ("APP_SECRET", "VERIFY_TOKEN", "FLOW_PRIVATE_KEY", "FLOW_PRIVATE_KEY_PASSPHRASE")
    }


def test_the_connector_offers_the_sign_up_first_then_the_paste():
    (channel,) = _spec().provides
    connector = channel.connector
    assert connector is not None
    assert (connector.id, connector.cardinality) == (CONNECTOR_ID, "many")
    assert (connector.noun.one, connector.noun.many) == ("number", "numbers")
    assert {label.key: label.label for label in connector.details_labels} == {
        "waba_id": "Messaging account id",
        "display_phone_number": "Number",
    }
    signup, paste = connector.ways
    assert (signup.id, signup.label, signup.credential.kind, signup.page) == (
        "signup",
        "Sign up with Meta",
        "external",
        "/signup",
    )
    assert (paste.id, paste.label, paste.credential.kind) == ("paste", "Enter the values yourself", "form")
    assert [(field.key, field.secret) for field in signup.credential.fields] == [("pin", True)]
    assert [(field.key, field.secret) for field in paste.credential.fields] == [
        ("phone_number_id", False),
        ("waba_id", False),
        ("access_token", True),
        ("pin", True),
    ]
    assert all(field.required for way in connector.ways for field in way.credential.fields)


def test_packaged_copy_is_identical_to_the_root_spec():
    assert _PACKAGED_SPEC.read_bytes() == _ROOT_SPEC.read_bytes()


def test_packaged_spec_is_declared_in_package_data():
    package_data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"][
        "package-data"
    ]
    owning_packages = [pkg for pkg, files in package_data.items() if "tai-plugin.yml" in files]
    assert owning_packages == ["tai42_channel_whatsapp"], (
        "tai-plugin.yml must be shipped by exactly the tai42_channel_whatsapp package-data key; "
        f"found {owning_packages!r} — a wrong/missing key means the wheel omits the spec"
    )


def test_pyproject_ships_the_docs_tree_as_package_data():
    package_data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"][
        "package-data"
    ]
    assert "docs/*" in package_data["tai42_channel_whatsapp"], (
        "the in-package docs/ tree must ship via the 'docs/*' glob on the "
        "'tai42_channel_whatsapp' [tool.setuptools.package-data] key, or the wheel omits docs/index.mdx"
    )
