"""tai-plugin.yml: the shipped plugin spec validates and stays in sync."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import yaml
from tai42_contract.plugins import PluginSpec

from tai42_channel_twilio.channel_door import CONNECTOR_ID, STATUS_PATH

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROOT_SPEC = _REPO_ROOT / "tai-plugin.yml"
_PACKAGED_SPEC = _REPO_ROOT / "src" / "tai42_channel_twilio" / "tai-plugin.yml"


def _spec() -> PluginSpec:
    return PluginSpec.model_validate(yaml.safe_load(_ROOT_SPEC.read_text(encoding="utf-8")))


def test_plugin_spec_validates_and_names_this_listing():
    spec = _spec()
    assert spec.ref == "tai42/channel-twilio"
    for item in spec.provides:
        if item.module is not None:
            assert importlib.util.find_spec(item.module) is not None, (
                f"provides entry {item.name!r} names module {item.module!r} which does not resolve"
            )


def test_the_channel_item_ships_the_connector_of_its_numbers():
    (item,) = _spec().provides
    connector = item.connector
    assert connector is not None
    assert connector.id == CONNECTOR_ID
    assert connector.cardinality == "many"
    assert (connector.noun.one, connector.noun.many) == ("number", "numbers")
    assert [(label.key, label.label) for label in connector.details_labels] == [("account_sid", "Account SID")]
    assert connector.sub_services == {}

    (way,) = connector.ways
    assert (way.id, way.label, way.credential.kind) == ("paste", "Enter the values yourself", "form")
    assert [(field.key, field.required, field.secret, field.target) for field in way.credential.fields] == [
        ("account_sid", True, False, "env"),
        ("auth_token", True, True, "env"),
        ("from_number", True, False, "env"),
    ]
    assert way.credential.fields[-1].label == (
        "From number: the Twilio number people text, as +15550001111; a WhatsApp sender as whatsapp:+15550001111"
    )


def test_the_status_route_names_its_number():
    (item,) = _spec().provides
    assert item.routes is not None
    assert [path.path for path in item.routes.paths] == ["/inbound", f"{STATUS_PATH}/{{identity}}"]


def test_plugin_spec_matches_the_project_metadata():
    project = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    spec = _spec()
    assert spec.package == project["name"]
    assert spec.version == project["version"]
    assert spec.description == project["description"]


def test_packaged_copy_is_identical_to_the_root_spec():
    assert _PACKAGED_SPEC.read_bytes() == _ROOT_SPEC.read_bytes()


def test_packaged_spec_is_declared_in_package_data():
    package_data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"][
        "package-data"
    ]
    owning_packages = [pkg for pkg, files in package_data.items() if "tai-plugin.yml" in files]
    assert owning_packages == ["tai42_channel_twilio"], (
        "tai-plugin.yml must be shipped by exactly the tai42_channel_twilio package-data key; "
        f"found {owning_packages!r} — a wrong/missing key means the wheel omits the spec"
    )


def test_pyproject_ships_the_docs_tree_as_package_data():
    package_data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"][
        "package-data"
    ]
    assert "docs/*" in package_data["tai42_channel_twilio"], (
        "the in-package docs/ tree must ship via the 'docs/*' glob on the "
        "'tai42_channel_twilio' [tool.setuptools.package-data] key, or the wheel omits docs/index.mdx"
    )
