"""``tai serve``: the Click command's arguments, its launch defaults and errors, and the
process ``main`` that bootstraps the env before it.

The command hands off to the serve runtime's ``run_mcp_app``, which these tests replace.
"""

from __future__ import annotations

import importlib

import pytest
from click.testing import CliRunner
from tai42_cli import boot_env

import tai42_skeleton.cli.mcp_app as mcp_app
import tai42_skeleton.cli.serve as serve
from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.settings import cache as settings_cache

# The ``tai42_skeleton.config`` package exports the ``config_mode`` function under the
# submodule's own name, so the submodule is looked up by its dotted name.
config_mode_module = importlib.import_module("tai42_skeleton.config.config_mode")


def test_cli_forwards_parsed_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}
    monkeypatch.setattr(mcp_app, "run_mcp_app", lambda **kw: captured.update(kw) or 0)

    result = CliRunner().invoke(
        serve.cli,
        [
            "--manifest-path",
            "m.yaml",
            "--transport",
            "HTTP",
            "--host",
            "1.2.3.4",
            "--port",
            "9001",
            "--workers",
            "2",
            "--timeout-keep-alive",
            "5",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["manifest_path"] == "m.yaml"
    assert captured["transport"] == "http"  # lowercased before forwarding
    assert captured["host"] == "1.2.3.4"
    assert captured["port"] == 9001
    assert captured["workers"] == 2
    assert captured["uvicorn_kwargs"]["timeout_keep_alive"] == 5


def test_cli_answers_a_refused_identity_bind_with_its_text_and_a_failed_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(**_kwargs: object) -> int:
        raise IdentityBindError(door="mcp", cause="its principal is disabled")

    monkeypatch.setattr(mcp_app, "run_mcp_app", refused)

    result = CliRunner().invoke(serve.cli, ["--manifest-path", "m.yaml", "--transport", "stdio"])

    assert result.exit_code == 1
    assert "Error: the mcp door's identity cannot be bound: its principal is disabled" in result.output


def test_cli_holds_no_launch_settings_while_the_server_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    # The server runs inside ``run_mcp_app`` for the life of the process, while config
    # reloads retire settings generations; the serve command must not keep the launch
    # settings instance alive across that call.
    import gc
    import weakref

    still_held: list[bool] = []

    def _serve(**_kw) -> int:
        launch_settings = weakref.ref(settings_cache.app_args_settings())
        settings_cache.app_args_settings.cache_clear()
        gc.collect()
        still_held.append(launch_settings() is not None)
        return 0

    monkeypatch.setattr(mcp_app, "run_mcp_app", _serve)
    settings_cache.app_args_settings.cache_clear()
    result = CliRunner().invoke(serve.cli, ["--manifest-path", "m.yaml"])

    assert result.exit_code == 0, result.output
    assert still_held == [False], "the serve command kept its launch settings alive while serving"


def test_cli_manifest_default_comes_from_tai_manifest_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """TAI_MANIFEST_PATH is the single manifest env var: with no --manifest-path
    flag, the CLI resolves its default from it (via CoreSettings) end-to-end."""
    monkeypatch.setenv("TAI_MANIFEST_PATH", "/etc/tai/from-env.yaml")
    settings_cache.manifest_path.cache_clear()
    captured: dict = {}
    monkeypatch.setattr(mcp_app, "run_mcp_app", lambda **kw: captured.update(kw) or 0)
    try:
        result = CliRunner().invoke(serve.cli, [])
    finally:
        settings_cache.manifest_path.cache_clear()

    assert result.exit_code == 0, result.output
    assert captured["manifest_path"] == "/etc/tai/from-env.yaml"


def test_cli_keyboard_interrupt_exits_130(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(mcp_app, "run_mcp_app", boom)

    result = CliRunner().invoke(serve.cli, ["--manifest-path", "m.yaml"])

    assert result.exit_code == 130


def test_cli_known_error_becomes_click_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**kwargs):
        raise RuntimeError("launch failed")

    monkeypatch.setattr(mcp_app, "run_mcp_app", boom)

    result = CliRunner().invoke(serve.cli, ["--manifest-path", "m.yaml"])

    assert result.exit_code != 0
    assert "launch failed" in result.output


def test_main_invokes_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list = []
    monkeypatch.setattr(serve, "cli", lambda: called.append(True))
    monkeypatch.setattr(config_mode_module, "config_mode", lambda: "external")

    serve.main()

    assert called == [True]


def test_main_bootstraps_env_in_file_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(serve, "cli", lambda: None)
    monkeypatch.setattr(config_mode_module, "config_mode", lambda: "file")
    monkeypatch.setattr(boot_env, "load_boot_dotenv", lambda path: called.append(True))

    serve.main()

    assert called == [True]


def test_main_skips_env_bootstrap_in_a_non_file_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[bool] = []
    monkeypatch.setattr(serve, "cli", lambda: None)
    monkeypatch.setattr(config_mode_module, "config_mode", lambda: "external")
    monkeypatch.setattr(boot_env, "load_boot_dotenv", lambda path: called.append(True))

    serve.main()

    assert called == []
