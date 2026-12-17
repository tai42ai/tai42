"""Offline ``manifest validate`` and ``config lint`` — no server required.

Both load a manifest file and run it through the in-repo :class:`Manifest` model;
a valid file is accepted, a broken one is rejected loudly with the model's error and
a non-zero exit. ``config lint`` additionally checks that required registered
settings resolve. No client, database, or Redis is touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator

import pytest
import typer
from click.testing import CliRunner
from tai42_cli import app as app_module
from tai42_kit.capability_testing import argv_without_capabilities
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from ..db import _chain_plugin as probe
from ..db import _hook_editable


def _config_lint_in_a_clean_process(*args: str) -> tuple[int, str]:
    """``tai config lint`` in its own interpreter, with this process's environment and directory.

    The lint reads the process-wide settings registry, so it runs where only the groups
    its own command imports are registered, never a group another test imported here.
    Returns the exit code and the combined output.
    """
    result = subprocess.run(
        [sys.executable, "-c", "from tai42_cli.app import app; app()", "config", "lint", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr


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
    assert "invalid manifest" in result.output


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

    exit_code, output = _config_lint_in_a_clean_process(str(path))
    assert exit_code == 0, output
    assert "is valid" in output
    assert "required settings resolve" in output


def test_config_lint_rejects_broken_manifest(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_BROKEN_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["config", "lint", str(path)])
    assert result.exit_code != 0
    assert "invalid manifest" in result.output


_NESTED_UNKNOWN_KEY_MANIFEST = """
api_tools:
  expose_destrutive: false
"""


def test_config_lint_refuses_an_unknown_nested_key_naming_it(tmp_path) -> None:
    path = tmp_path / "manifest.yml"
    path.write_text(_NESTED_UNKNOWN_KEY_MANIFEST, encoding="utf-8")

    result = CliRunner().invoke(app_module.app, ["config", "lint", str(path)])
    assert result.exit_code != 0
    assert "invalid manifest" in result.output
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
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONIOENCODING", "LANG", "LC_CTYPE"}}
    env.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
    result = subprocess.run(
        [sys.executable, "-c", "from tai42_cli.app import app; app()", "config", "lint", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=WAIT_TIMEOUT_S,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "is valid" in result.stderr


def test_config_lint_without_manifest_still_checks_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_MANIFEST_PATH", raising=False)
    exit_code, output = _config_lint_in_a_clean_process()
    assert exit_code == 0, output
    assert "required settings resolve" in output


def test_config_lint_flags_unresolved_required_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    # A required setting whose env var is absent must fail the lint loudly.
    from tai42_kit.settings import SettingsClassInfo, SettingsFieldInfo

    field = SettingsFieldInfo(
        name="token",
        env_var="TAI_LINT_TEST_REQUIRED",
        type="str",
        default=None,
        required=True,
        secret=False,
        description="",
        nested_group=None,
        accepted_env_vars=["TAI_LINT_TEST_REQUIRED"],
    )
    group = SettingsClassInfo(
        name="LintProbe",
        module="probe",
        qualname="probe.LintProbe",
        fields=[field],
        env_prefix="TAI_LINT_TEST_",
        env_prefix_owned=False,
    )

    import tai42_kit.settings as kit_settings

    import tai42_skeleton.app.route_registry as route_registry

    monkeypatch.setattr(kit_settings, "registered_settings", lambda: [group])
    monkeypatch.setattr(route_registry, "load_api_routes", list)
    monkeypatch.delenv("TAI_LINT_TEST_REQUIRED", raising=False)

    result = CliRunner().invoke(app_module.app, ["config", "lint"])
    assert result.exit_code != 0
    assert "required settings do not resolve" in result.output


def test_validate_manifest_file_rejects_unreadable_yaml(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    bad = tmp_path / "manifest.yml"
    bad.write_text("key: [unterminated\n", encoding="utf-8")
    with pytest.raises(typer.BadParameter, match="could not read manifest YAML"):
        validate_manifest_file(str(bad))


def test_validate_manifest_file_rejects_non_mapping(tmp_path) -> None:
    from tai42_skeleton.cli.offline import validate_manifest_file

    scalar = tmp_path / "manifest.yml"
    scalar.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(typer.BadParameter, match="YAML mapping"):
        validate_manifest_file(str(scalar))


def test_validate_manifest_file_rejects_invalid_manifest_shape(tmp_path) -> None:
    # A well-formed YAML mapping that violates the ``Manifest`` model surfaces the
    # model's validation error, not a raw traceback.
    from tai42_skeleton.cli.offline import validate_manifest_file

    invalid = tmp_path / "manifest.yml"
    invalid.write_text("mcp: not-a-list\n", encoding="utf-8")
    with pytest.raises(typer.BadParameter, match="invalid manifest"):
        validate_manifest_file(str(invalid))


def test_config_lint_treats_an_empty_manifest_path_as_unset(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    # The settings layer's empty-is-absent rule: an exported empty TAI_MANIFEST_PATH names no file.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TAI_MANIFEST_PATH", "")
    exit_code, output = _config_lint_in_a_clean_process()
    assert exit_code == 0, output
    assert "skipping manifest shape check" in output


_DISCOVERED_CONNECTOR = {
    "item": "remote",
    "cardinality": "one",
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

    assert excinfo.value.message == probe.missing_connector_refusal("Chainprobe")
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

    assert excinfo.value.message == probe.missing_connector_refusal("H", _hook_editable.TOOLS_MODULE)
