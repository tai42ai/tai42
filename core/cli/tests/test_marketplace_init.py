"""``tai marketplace init`` / ``schema`` — local scaffolding, no server.

The scaffolded tree must parse as a plugin spec and its docs must satisfy the
front-matter contract as-is. ``tai42_kit`` (which owns ``load_plugin_spec`` /
``validate_docs``) is walled out of this client and is not installed in its
scoped env, so the invariants are checked here against the ``tai42_contract``
``PluginSpec`` model the loader validates with, plus the same front-matter shape
the docs validator enforces.
"""

from __future__ import annotations

import compileall
import json
import re
import shutil
import subprocess
import zipfile
from importlib import resources
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError
from tai42_contract.plugins import PluginSpec

from tai42_cli import app as app_module
from tai42_cli.commands import marketplace as marketplace_cmd

from .remote_harness import visible

_FRONT_MATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


def _run(args: list[str]):
    return CliRunner().invoke(app_module.app, args)


def _load_spec(plugin_dir: Path) -> PluginSpec:
    """Replicate ``load_plugin_spec``: parse the yml and validate the model."""
    raw = yaml.safe_load((plugin_dir / "tai-plugin.yml").read_text())
    return PluginSpec.model_validate(raw)


def _assert_docs_front_matter(plugin_dir: Path) -> None:
    """The docs contract's core: a leading ``---`` block that is exactly a
    ``title`` + ``description`` mapping of single-line strings."""
    text = (plugin_dir / "docs" / "index.mdx").read_text()
    match = _FRONT_MATTER_RE.match(text)
    assert match is not None, "docs/index.mdx must open with a front-matter block"
    meta = yaml.safe_load(match.group(1))
    assert set(meta) == {"title", "description"}, meta
    for value in meta.values():
        assert isinstance(value, str)
        assert value
        assert "\n" not in value


def _init(tmp_path: Path, name: str, *flags: str) -> Path:
    dest = tmp_path / name
    result = _run(["marketplace", "init", name, *flags, "--dir", str(dest)])
    assert result.exit_code == 0, result.output
    return dest


def _assert_whole_tree(dest: Path, spec: PluginSpec) -> None:
    for name in ("README.md", "CHANGELOG.md", "LICENSE", "NOTICE", "version.txt"):
        assert (dest / name).is_file(), name
    assert (dest / "version.txt").read_text().strip() == spec.version
    _assert_docs_front_matter(dest)


def test_init_tool_is_a_module_item_whose_package_ships_its_module(tmp_path: Path) -> None:
    dest = _init(tmp_path, "acme-tools", "--kind", "tool")
    spec = _load_spec(dest)
    assert spec.name == "acme-tools"
    assert spec.package == "acme-tools"
    assert spec.contract is not None
    (item,) = spec.provides
    assert item.kind.value == "tool"
    assert item.module == "acme_tools.tools"
    assert item.connector is None
    assert (dest / "src" / "acme_tools" / "tools.py").is_file()
    assert (dest / "pyproject.toml").is_file()
    _assert_whole_tree(dest, spec)


def test_the_tool_package_built_from_the_scaffold_ships_its_one_spec_with_its_docs_beside_it(tmp_path: Path) -> None:
    dest = _init(tmp_path, "acme-tools", "--kind", "tool")
    # The published path: the wheel is built from the sdist, so what the sdist leaves out is missing here.
    built = subprocess.run(
        ["uv", "build", "--out-dir", str(tmp_path / "dist")], cwd=dest, capture_output=True, text=True, check=False
    )
    assert built.returncode == 0, built.stderr
    (wheel,) = (tmp_path / "dist").glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert [name for name in names if name.endswith("tai-plugin.yml")] == ["acme_tools/tai-plugin.yml"]
        assert [name for name in names if "docs/" in name] == ["acme_tools/docs/index.mdx"]
        spec = PluginSpec.model_validate(yaml.safe_load(archive.read("acme_tools/tai-plugin.yml")))
    assert spec == _load_spec(dest)


@pytest.mark.parametrize("kind", ["tool", "mcp-server"])
def test_the_docs_page_s_install_line_names_the_new_plugin(tmp_path: Path, kind: str) -> None:
    dest = _init(tmp_path, "acme-status", "--kind", kind)
    spec = _load_spec(dest)
    lines = (dest / "docs" / "index.mdx").read_text().splitlines()
    assert [line for line in lines if line.startswith("tai marketplace install")] == [
        f"tai marketplace install {spec.namespace}/{spec.name}"
    ]


def test_init_mcp_server_is_descriptor_only_no_contract(tmp_path: Path) -> None:
    dest = _init(tmp_path, "mcp-relay", "--kind", "mcp-server")
    spec = _load_spec(dest)
    assert spec.name == "mcp-relay"
    assert spec.package is None
    assert spec.contract is None  # an all-mcp-server spec declares no contract
    (item,) = spec.provides
    assert item.kind.value == "mcp-server"
    assert item.mcp is not None
    assert item.mcp.type == "http"
    assert item.module is None
    assert item.connector is None
    _assert_whole_tree(dest, spec)


@pytest.mark.parametrize("kind", ["tool", "mcp-server"])
def test_with_an_oauth_connector_the_item_ships_the_block_of_one_oauth_way(tmp_path: Path, kind: str) -> None:
    dest = _init(tmp_path, "acme", "--kind", kind, "--with-connector", "oauth")
    spec = _load_spec(dest)
    (item,) = spec.provides
    assert item.kind.value == kind
    connector = item.connector
    assert connector is not None
    assert connector.id == "acme"
    (way,) = connector.ways
    assert way.credential.kind == "oauth"
    assert way.credential.oauth is not None
    assert way.credential.oauth.endpoints is not None
    if kind == "mcp-server":
        # It serves the connector's sub-services and carries no ``mcp`` block of its own.
        assert item.mcp is None
        assert list(connector.sub_services) == ["acme"]
    else:
        assert item.module == "acme_tools.tools"
    _assert_whole_tree(dest, spec)


@pytest.mark.parametrize("kind", ["tool", "mcp-server"])
def test_with_a_none_connector_the_item_ships_a_form_way_of_its_fields(tmp_path: Path, kind: str) -> None:
    dest = _init(tmp_path, "acme", "--kind", kind, "--with-connector", "none")
    spec = _load_spec(dest)
    (item,) = spec.provides
    connector = item.connector
    assert connector is not None
    (way,) = connector.ways
    assert way.credential.kind == "form"
    assert way.credential.oauth is None
    assert [(field.key, field.secret) for field in way.credential.fields] == [("api_token", True)]
    _assert_whole_tree(dest, spec)


def test_the_oauth_scaffold_without_endpoints_is_a_discovered_sign_in(tmp_path: Path) -> None:
    # The scaffold's comment: leave ``endpoints`` and ``issuer`` out to read them from the server's metadata.
    dest = _init(tmp_path, "acme", "--kind", "mcp-server", "--with-connector", "oauth")
    raw = yaml.safe_load((dest / "tai-plugin.yml").read_text())
    sign_in = raw["provides"][0]["connector"]["ways"][0]["credential"]["oauth"]
    del sign_in["endpoints"], sign_in["issuer"]
    connector = PluginSpec.model_validate(raw).provides[0].connector
    assert connector is not None
    assert connector.is_discovered


def test_the_tool_oauth_scaffold_says_to_keep_the_endpoints_and_issuer_it_needs(tmp_path: Path) -> None:
    dest = _init(tmp_path, "acme", "--kind", "tool", "--with-connector", "oauth")
    text = (dest / "tai-plugin.yml").read_text()
    comment = " ".join(line.strip().lstrip("# ") for line in text.splitlines() if line.strip().startswith("#"))
    assert "keep both ``endpoints`` and ``issuer``" in comment
    raw = yaml.safe_load(text)
    sign_in = raw["provides"][0]["connector"]["ways"][0]["credential"]["oauth"]
    del sign_in["endpoints"], sign_in["issuer"]
    with pytest.raises(ValidationError, match="discovered sign-in"):
        PluginSpec.model_validate(raw)


@pytest.mark.parametrize("kind", ["tool", "mcp-server"])
@pytest.mark.parametrize("page", ["tai-plugin.yml", "docs/index.mdx"])
def test_the_oauth_scaffold_names_the_command_that_stores_the_vendor_app(tmp_path: Path, kind: str, page: str) -> None:
    dest = _init(tmp_path, "acme", "--kind", kind, "--with-connector", "oauth")
    text = " ".join(line.strip().lstrip("# ") for line in (dest / page).read_text().splitlines())
    assert "tai connectors vendor-app set" in text
    assert _run(["connectors", "vendor-app", "set", "--help"]).exit_code == 0


@pytest.mark.parametrize("kind", ["tool", "mcp-server"])
def test_the_readme_names_the_checks_there_are(tmp_path: Path, kind: str) -> None:
    readme = " ".join((_init(tmp_path, "acme", "--kind", kind) / "README.md").read_text().split())
    assert "Check `tai-plugin.yml` against the JSON Schema that `tai marketplace schema` prints." in readme
    assert "The marketplace checks the docs when you publish a version." in readme


def test_init_leaves_out_the_bytecode_an_installer_compiled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    installed = tmp_path / "site" / "tai42_cli"
    with resources.as_file(resources.files("tai42_cli") / "templates") as templates:
        shutil.copytree(templates, installed / "templates", ignore=shutil.ignore_patterns("__pycache__"))
    own = {path.relative_to(installed / "templates" / "tool") for path in (installed / "templates" / "tool").rglob("*")}
    assert compileall.compile_dir(installed, quiet=1)
    assert list(installed.rglob("*.pyc"))
    monkeypatch.setattr(marketplace_cmd.resources, "files", lambda _package: installed)
    dest = _init(tmp_path, "acme-tools", "--kind", "tool")
    assert {path.relative_to(dest) for path in dest.rglob("*")} == own


def test_init_rejects_an_unknown_connector_way(tmp_path: Path) -> None:
    result = _run(
        ["marketplace", "init", "iota", "--kind", "tool", "--with-connector", "saml", "--dir", str(tmp_path / "i")]
    )
    assert result.exit_code != 0
    assert "with-connector" in result.output


@pytest.mark.parametrize("kind", ["connector", "agent-kind"])
def test_init_rejects_a_kind_it_does_not_scaffold(tmp_path: Path, kind: str) -> None:
    result = _run(["marketplace", "init", "iota", "--kind", kind, "--dir", str(tmp_path / "iota")])
    assert result.exit_code != 0
    assert "kind" in result.output


def test_init_rejects_bad_name(tmp_path: Path) -> None:
    result = _run(["marketplace", "init", "Bad_Name", "--kind", "mcp-server", "--dir", str(tmp_path / "x")])
    assert result.exit_code != 0
    assert "NAME" in result.output


def test_init_refuses_existing_dir(tmp_path: Path) -> None:
    dest = tmp_path / "taken"
    dest.mkdir()
    result = _run(["marketplace", "init", "taken", "--kind", "mcp-server", "--dir", str(dest)])
    assert result.exit_code != 0
    # The refusal message interpolates the long resolved ``dest`` path, so rich can
    # wrap it mid-phrase inside the error panel; assert against the de-framed,
    # de-wrapped text so the phrase reads regardless of the width rich rendered at.
    assert "already exists" in visible(result.output)


def test_schema_is_valid_json_with_provides() -> None:
    result = _run(["marketplace", "schema"])
    assert result.exit_code == 0, result.output
    parsed = json.loads(result.output)
    assert "provides" in parsed["properties"]


def test_templates_are_packaged() -> None:
    """Each kind's tree and its items ship as package data (importlib.resources sees them),
    so the wheel carries them and ``init`` never reads off the source tree."""
    root = resources.files("tai42_cli") / "templates"
    for kind in ("tool", "mcp-server"):
        base = root / kind
        assert (base / "tai-plugin.yml").is_file()
        assert (base / "docs" / "index.mdx").is_file()
        for name in ("README.md", "CHANGELOG.md", "LICENSE", "NOTICE", "version.txt"):
            assert (base / name).is_file(), (kind, name)
        for item in ("plain", "oauth", "none"):
            assert (root / f"{kind}-items" / f"{item}.yml").is_file(), (kind, item)
