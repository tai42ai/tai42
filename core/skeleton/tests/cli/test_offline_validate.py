"""Offline ``manifest validate`` and ``config lint`` — no server required.

Both load a manifest file and run it through the in-repo :class:`Manifest` model;
a valid file is accepted, a broken one is rejected loudly, its refused fields and
their rules named, with a non-zero exit. Neither checks any setting. No client, database, or Redis is touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import typer
from click.testing import CliRunner
from tai42_cli import app as app_module
from tai42_contract.config.manager import CONFIG_DIR_ENV
from tai42_kit.capability_testing import argv_without_capabilities
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from .._ascii_locale import run_python_under_ascii_locale
from .._deployment_env import recapture_deployment_env
from ..db import _chain_plugin as probe
from ..db import _hook_editable

_VALID_MANIFEST = """
tools:
  - title: toolbox
    module: tai42_skeleton.examples
    include: []
"""

_BROKEN_MANIFEST = """
tools:
  - module: 123
"""


def test_manifest_validate_accepts_valid(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_VALID_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["manifest", "validate", str(path)])
    assert result.exit_code == 0, result.output
    assert "is valid" in result.output


def test_manifest_validate_rejects_broken(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_BROKEN_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["manifest", "validate", str(path)])
    assert result.exit_code != 0
    assert "is not a valid manifest" in _unwrapped(result.output)


def test_manifest_validate_missing_file() -> None:
    result = CliRunner().invoke(app_module.app, ["manifest", "validate", "/no/such/manifest.yml"])
    assert result.exit_code != 0
    assert "manifest file not found: /no/such/manifest.yml" in result.output


def test_offline_leaves_have_no_completion_flags() -> None:
    # The offline holders are built with completion disabled, so these leaves do not
    # advertise ``--install-completion``/``--show-completion``.
    for path in (["config", "lint", "--help"], ["manifest", "validate", "--help"]):
        result = CliRunner().invoke(app_module.app, path)
        assert result.exit_code == 0, result.output
        assert "--install-completion" not in result.output
        assert "--show-completion" not in result.output


def test_offline_leaves_have_no_json_flag() -> None:
    # The offline validators emit human diagnostics and an exit code only; they never
    # honor ``--json``, so the flag must not be advertised on their help.
    for path in (["config", "lint", "--help"], ["manifest", "validate", "--help"]):
        result = CliRunner().invoke(app_module.app, path)
        assert result.exit_code == 0, result.output
        assert "--json" not in result.output


def test_config_lint_accepts_valid(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_VALID_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["config", "lint", str(path)])
    assert result.exit_code == 0, result.output
    assert "is valid" in result.output
    assert "setting" not in result.output


def test_config_lint_rejects_broken_manifest(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_BROKEN_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["config", "lint", str(path)])
    assert result.exit_code != 0
    assert "is not a valid manifest" in _unwrapped(result.output)


_NESTED_UNKNOWN_KEY_MANIFEST = """
api_tools:
  expose_destrutive: false
"""


def test_config_lint_refuses_an_unknown_nested_key_naming_it(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_NESTED_UNKNOWN_KEY_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["config", "lint", str(path)])
    assert result.exit_code != 0
    assert "is not a valid manifest" in _unwrapped(result.output)
    assert "api_tools.expose_destrutive" in result.output


def test_manifest_validate_refuses_an_unknown_nested_key_naming_it(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_NESTED_UNKNOWN_KEY_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["manifest", "validate", str(path)])
    assert result.exit_code != 0
    assert "api_tools.expose_destrutive" in result.output


def test_config_lint_missing_file_is_usage_error(tmp_path) -> None:
    missing = tmp_path / "nope.yml"
    result = CliRunner().invoke(app_module.app, ["config", "lint", str(missing)])
    assert result.exit_code != 0
    assert "not found" in result.output


@pytest.mark.parametrize("command", [["config", "lint"], ["manifest", "validate"]])
def test_the_read_error_of_a_manifest_in_a_directory_it_cannot_search_is_named(tmp_path, command: list[str]) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    path = locked / "manifest.yml"
    path.write_text(_VALID_MANIFEST, encoding="utf-8")
    locked.chmod(0o600)
    try:
        result = subprocess.run(
            argv_without_capabilities(
                [sys.executable, "-c", "from tai42_cli.app import app; app()", *command, str(path)]
            ),
            capture_output=True,
            text=True,
            env={**os.environ, "COLUMNS": "500"},
            timeout=WAIT_TIMEOUT_S,
            check=False,
        )
    finally:
        locked.chmod(0o700)

    assert result.returncode == 2, result.stdout + result.stderr
    assert f"could not read manifest YAML: [Errno 13] Permission denied: '{path}'" in result.stderr
    assert "not found" not in result.stderr


def test_config_lint_reads_a_utf8_manifest_whatever_the_locale(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_bytes(b"# caf\xc3\xa9\n" + _VALID_MANIFEST.encode("utf-8"))
    result = run_python_under_ascii_locale("-c", "from tai42_cli.app import app; app()", "config", "lint", str(path))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "is valid" in result.stderr


def test_config_lint_without_a_manifest_claims_nothing_about_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)
    result = CliRunner().invoke(app_module.app, ["config", "lint"])
    assert result.exit_code == 0, result.output
    assert "skipping manifest shape check" in result.output
    assert "setting" not in result.output


@pytest.mark.parametrize("command", [["config", "lint"], ["manifest", "validate"]])
def test_an_empty_manifest_file_is_valid(tmp_path, command: list[str]) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text("", encoding="utf-8")
    result = CliRunner().invoke(app_module.app, [*command, str(path)])
    assert result.exit_code == 0, result.output
    assert "is valid" in result.output


@pytest.mark.parametrize("command", [["config", "lint"], ["manifest", "validate"]])
@pytest.mark.parametrize("text", ["[]\n", "false\n", "0\n"])
def test_a_manifest_file_holding_an_empty_list_or_false_is_a_usage_error(
    tmp_path, text: str, command: list[str]
) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(text, encoding="utf-8")
    result = CliRunner().invoke(app_module.app, [*command, str(path)])
    assert result.exit_code == 2, result.output
    assert "manifest must be a YAML mapping" in result.output


def _unwrapped(output: str) -> str:
    """The text of a framed error, its wrapped lines joined."""
    return " ".join(output.replace("│", " ").split())


_MARKED_MANIFEST = 'default_routers: !ENV "${OFFLINE_ROUTERS}"\n'


@pytest.fixture
def stored_env(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The stored settings file of the deployment the check runs for; no variable of the test's manifest is set."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config_dir))
    monkeypatch.delenv("OFFLINE_ROUTERS", raising=False)
    return config_dir / ".env"


@pytest.mark.usefixtures("process_env_restored")
def test_a_variable_kept_only_in_the_stored_settings_counts_as_set(tmp_path, stored_env: Path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_MARKED_MANIFEST, encoding="utf-8")
    result = CliRunner().invoke(app_module.app, ["manifest", "validate", str(path)])
    assert result.exit_code == 2
    assert "OFFLINE_ROUTERS" in result.output

    stored_env.write_text("OFFLINE_ROUTERS=none\n", encoding="utf-8")
    result = CliRunner().invoke(app_module.app, ["manifest", "validate", str(path)])
    assert result.exit_code == 0, result.output


@pytest.mark.usefixtures("process_env_restored")
def test_the_process_value_of_a_variable_wins_over_the_stored_one(
    tmp_path, stored_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    path = tmp_path / "manifest.yml"
    path.write_text(_MARKED_MANIFEST, encoding="utf-8")
    stored_env.write_text("OFFLINE_ROUTERS=bogus\n", encoding="utf-8")
    monkeypatch.setenv("OFFLINE_ROUTERS", "none")
    recapture_deployment_env()
    validate_manifest_file(path)

    monkeypatch.setenv("OFFLINE_ROUTERS", "")
    recapture_deployment_env()
    with pytest.raises(typer.BadParameter, match="is not a valid manifest"):
        validate_manifest_file(path)


@pytest.mark.usefixtures("process_env_restored")
def test_stored_settings_a_server_refuses_are_a_usage_error(tmp_path, stored_env: Path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_VALID_MANIFEST, encoding="utf-8")
    stored_env.write_text("OFFLINE_KEY=1\noffline_key=2\n", encoding="utf-8")
    result = CliRunner().invoke(app_module.app, ["manifest", "validate", str(path)])
    assert result.exit_code == 2, result.output
    assert "OFFLINE_KEY and offline_key" in _unwrapped(result.output)


_VALUE = "kept4nobody"


@pytest.mark.usefixtures("process_env_restored")
@pytest.mark.parametrize("command", [["config", "lint"], ["manifest", "validate"]])
@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("mcp: !ENV ${OFFLINE_STORED}\n", "mcp: Input should be a valid list"),
        (f"mcp: {_VALUE}\n", "mcp: Input should be a valid list"),
        (f"default_routers: {_VALUE}\n", "default_routers: "),
        (f"key: {_VALUE}\nother: [{_VALUE}\n", "is not valid YAML at line 3, column 1"),
        (f"mcp:\n  key: {_VALUE}1\n  key: {_VALUE}2\n", "is not valid YAML at line 3, column 3"),
        (f"mcp: !!int {_VALUE}\n", "holds a value its YAML tag does not take (ValueError)"),
        ("mcp: !ENV tag:yaml.org,2002:float ${OFFLINE_STORED}\n", "holds a value its YAML tag does not take"),
    ],
    ids=["stored value", "written value", "model rule", "no yaml", "key twice", "tag", "stored value and tag"],
)
def test_a_refused_manifest_is_named_by_its_field_and_rule_never_by_a_value(
    tmp_path, stored_env: Path, command: list[str], text: str, named: str
) -> None:
    stored_env.write_text(f"OFFLINE_STORED={_VALUE}\n", encoding="utf-8")
    path = tmp_path / "manifest.yml"
    path.write_text(text, encoding="utf-8")
    result = CliRunner().invoke(app_module.app, [*command, str(path)])
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit)
    assert named in _unwrapped(result.output)
    assert _VALUE not in result.output


@pytest.mark.parametrize("command", [["config", "lint"], ["manifest", "validate"]])
def test_a_broken_spec_of_an_installed_plugin_is_one_error_naming_it(
    tmp_path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(json.dumps({"tools": [{"title": "Chainprobe", "module": probe.TOOLS_MODULE}]}), encoding="utf-8")
    with probe.installed_on_sys_path(tmp_path / "site", monkeypatch, spec_text="package: [unterminated\n"):
        result = CliRunner().invoke(app_module.app, [*command, str(path)])
    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit)
    assert f"invalid plugin spec packaged in distribution '{probe.DIST}'" in _unwrapped(result.output)


def test_validate_manifest_file_rejects_unreadable_yaml(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    bad = tmp_path / "manifest.yml"
    bad.write_text("key: [unterminated\n", encoding="utf-8")
    with pytest.raises(typer.BadParameter, match="is not valid YAML at line"):
        validate_manifest_file(str(bad))


def test_validate_manifest_file_rejects_non_mapping(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    scalar = tmp_path / "manifest.yml"
    scalar.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(typer.BadParameter, match="YAML mapping"):
        validate_manifest_file(str(scalar))


def test_validate_manifest_file_rejects_invalid_manifest_shape(tmp_path) -> None:
    # A well-formed YAML mapping that violates the ``Manifest`` model names the
    # refused field and its rule, not a raw traceback.
    from tai42_skeleton.cli.offline import validate_manifest_file

    invalid = tmp_path / "manifest.yml"
    invalid.write_text("mcp: not-a-list\n", encoding="utf-8")
    with pytest.raises(typer.BadParameter, match="is not a valid manifest"):
        validate_manifest_file(str(invalid))


def test_validate_manifest_file_names_a_row_s_faults_without_its_header_s_value(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    row = {"config": {"url": "https://x", "headers": {"Authorization": "Bearer a\ns3cret"}}}
    path = tmp_path / "manifest.yml"
    path.write_text(json.dumps({"mcp": [row]}), encoding="utf-8")
    with pytest.raises(typer.BadParameter) as refusal:
        validate_manifest_file(str(path))
    assert "mcp.0.title: Field required" in refusal.value.message
    assert "header 'Authorization' is not a legal header value" in refusal.value.message
    assert "s3cret" not in refusal.value.message


@pytest.mark.parametrize("command", [["manifest", "validate"], ["config", "lint"]])
def test_start_arguments_beside_a_url_are_refused_without_their_values(command: list[str], tmp_path) -> None:
    row = {"title": "srv", "config": {"url": "https://x", "args": ["--key", "s3cret"]}}
    path = tmp_path / "manifest.yml"
    path.write_text(json.dumps({"mcp": [row]}), encoding="utf-8")
    result = CliRunner().invoke(app_module.app, [*command, str(path)])
    assert result.exit_code != 0
    assert "launcher-only" in result.output
    assert "s3cret" not in result.output


def test_config_lint_treats_an_empty_manifest_path_as_unset(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # The settings layer's empty-is-absent rule: an exported empty TAI_MANIFEST_PATH names no file.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TAI_MANIFEST_PATH", "")
    result = CliRunner().invoke(app_module.app, ["config", "lint"])
    assert result.exit_code == 0, result.output
    assert "skipping manifest shape check" in result.output


_DISCOVERED_CONNECTOR = {
    "item": "remote",
    "plugin": "remote-tools",
    "display_name": "Remote",
    "connector": {
        "id": "remote",
        "category": "dev",
        "ways": [{"id": "signin", "label": "Sign in", "credential": {"kind": "oauth", "oauth": {}}}],
        "sub_services": {
            "main": {
                "id": "main",
                "display_name": "Main",
                "mcp_server": {"type": "http", "url": "https://mcp.example.com/mcp"},
            }
        },
    },
}


def test_validate_manifest_file_accepts_an_installed_connector_with_a_discovered_sign_in(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    path = tmp_path / "manifest.yml"
    path.write_text(json.dumps({"connectors": [_DISCOVERED_CONNECTOR]}), encoding="utf-8")
    validate_manifest_file(str(path))


@pytest.fixture(params=[False, True], ids=["ships", "uses"])
def connector_probe(request: pytest.FixtureRequest, tmp_path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A neutral plugin whose tool ships or uses a connector, on an isolated ``sys.path``."""
    with probe.installed_on_sys_path(
        tmp_path / "site", monkeypatch, spec_text=probe.connector_spec_yaml(uses=request.param)
    ):
        yield


@pytest.mark.usefixtures("connector_probe")
def test_validate_manifest_file_refuses_a_row_of_a_connector_item_without_its_connector(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    path = tmp_path / "manifest.yml"
    path.write_text(json.dumps({"tools": [{"title": "Chainprobe", "module": probe.TOOLS_MODULE}]}), encoding="utf-8")
    with pytest.raises(typer.BadParameter) as excinfo:
        validate_manifest_file(str(path))

    assert excinfo.value.message == probe.MISSING_CONNECTOR_REFUSAL
    assert probe.TOP_LEVEL not in sys.modules


@pytest.mark.usefixtures("connector_probe")
def test_validate_manifest_file_accepts_the_row_the_installer_writes(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    row = {"title": probe.TOOLS_MODULE, "module": probe.TOOLS_MODULE, "connector": probe.CONNECTOR}
    path = tmp_path / "manifest.yml"
    path.write_text(json.dumps({"tools": [row]}), encoding="utf-8")
    validate_manifest_file(str(path))


@pytest.mark.parametrize("shape", _hook_editable.SHAPES)
def test_validate_manifest_file_reads_an_editable_installs_spec_import_free(
    tmp_path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    install = _hook_editable.lay_out(
        tmp_path,
        shape,
        spec_text=probe.connector_spec_yaml(
            uses=False, dist=_hook_editable.DIST, tools_module=_hook_editable.TOOLS_MODULE
        ),
    )
    _hook_editable.activate(monkeypatch, install)
    path = tmp_path / "manifest.yml"
    path.write_text(json.dumps({"tools": [{"title": "H", "module": _hook_editable.TOOLS_MODULE}]}), encoding="utf-8")
    try:
        with pytest.raises(typer.BadParameter) as excinfo:
            validate_manifest_file(str(path))
    finally:
        _hook_editable.forget_modules()

    assert excinfo.value.message == probe.MISSING_CONNECTOR_REFUSAL
