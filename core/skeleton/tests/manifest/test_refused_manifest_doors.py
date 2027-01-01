"""No command, start or reload tells a value an ``!ENV`` marker gave a manifest it refuses, but its place and rule."""

from __future__ import annotations

import asyncio
import os
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from starlette.testclient import TestClient
from tai42_cli import app as app_module
from tai42_contract.config.manager import CONFIG_DIR_ENV

from tai42_skeleton import asgi
from tai42_skeleton.app import instance
from tai42_skeleton.cli import backend_runtime, mcp_app
from tai42_skeleton.config.file_manager import FileConfigManager
from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.manifest.refusals import InvalidManifestError
from tai42_skeleton.operations._broadcast import FleetBroadcastError

from .._writer_exit_edge import admit_change

_VALUE = "kept4nobody"
_STORED = "!ENV ${REFUSED_STORED}"
_STORED_ENV = {
    "REFUSED_STORED": _VALUE,
    "REFUSED_HOST": f"{{{_VALUE}}}.x",
    "REFUSED_ROUTERS": "api",
    "REFUSED_ENABLED": "true",
    "REFUSED_TYPE": "http",
}

pytestmark = pytest.mark.usefixtures("process_env_restored")


@pytest.fixture
def manifest_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The manifest this deployment is set to read, its stored settings holding ``_STORED_ENV``."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / ".env").write_text(
        "".join(f"{name}={value}\n" for name, value in _STORED_ENV.items()), encoding="utf-8"
    )
    path = tmp_path / "manifest.yml"
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config_dir))
    monkeypatch.setenv("TAI_MANIFEST_PATH", str(path))
    monkeypatch.setattr(instance.app, "_config_manager", FileConfigManager(str(config_dir)))
    return path


@pytest.fixture
def starting_app(manifest_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process's app as a start builds it, up to its boot read; what a start sets up around it is left out."""
    app = instance.app
    lifecycle = SimpleNamespace(read_boot_manifest=app.lifecycle.read_boot_manifest, on_reload=lambda _handler: None)
    starting = SimpleNamespace(config=app.config, lifecycle=lifecycle, stop_began=lambda _reason: True)
    for module in (mcp_app, backend_runtime):
        monkeypatch.setattr(module, "register_connector_log_redaction", lambda: None)
        monkeypatch.setattr(module, "install_record_redaction", lambda **_scope: None)
    monkeypatch.setattr(instance, "register_cli_process_state", lambda: None)
    monkeypatch.setattr(instance, "build_app", lambda: starting)
    monkeypatch.setattr(asgi, "_app_active", False)


def _command(*arguments: str) -> Callable[[Path], str]:
    def run(path: Path) -> str:
        args = [str(path) if argument == "FILE" else argument for argument in arguments]
        result = CliRunner().invoke(app_module.app, args)
        assert result.exit_code in (1, 2), result.output
        assert isinstance(result.exception, SystemExit), result.exception
        return " ".join(result.output.replace("│", " ").split())

    return run


def _start(start: Callable[[], Any]) -> Callable[[Path], str]:
    def run(_path: Path) -> str:
        with pytest.raises(InvalidManifestError) as refused:
            start()
        return "".join(traceback.format_exception(refused.value))

    return run


def _serve() -> None:
    with TestClient(asgi.create_app()):
        pytest.fail("the server started on a refused manifest")


def _reload(reload: Callable[[], Awaitable[str]]) -> Callable[[Path], str]:
    async def run() -> str:
        async with instance.app.app_context(Manifest.model_validate({})):
            return await reload()

    return lambda _path: asyncio.run(run())


async def _apply() -> str:
    """What a soft restart answers for this process's own reload, beside the traceback of its failure."""
    bus = instance.app._bus
    assert bus is not None
    admit_change(bus)
    with pytest.raises(FleetBroadcastError) as raised:
        await ConfigService.from_app().reload_fleet(None, change="the soft restart")
    entry, failure = raised.value.local, raised.value.__cause__
    assert entry is not None
    assert isinstance(failure, InvalidManifestError)
    assert entry.error == f"InvalidManifestError: {failure}"
    return f"{entry}\n{''.join(traceback.format_exception(failure))}"


async def _mcp_rows() -> str:
    """The traceback of the read every reload and re-probe of the MCP servers opens with."""
    os.environ.update(_STORED_ENV)
    with pytest.raises(InvalidManifestError) as refused:
        instance.app._refresh_manifest_mcp()
    return "".join(traceback.format_exception(refused.value))


_STARTS = [
    pytest.param(_start(_serve), id="serve"),
    pytest.param(_start(lambda: asyncio.run(mcp_app.run_stdio())), id="serve over stdio"),
    pytest.param(_start(lambda: asyncio.run(backend_runtime.run_backend([]))), id="backend"),
]
_DOORS = [
    pytest.param(_command("manifest", "validate", "FILE"), id="manifest validate"),
    pytest.param(_command("config", "lint", "FILE"), id="config lint"),
    pytest.param(_command("db", "status"), id="db status"),
    *_STARTS,
]
_RELOADS = [pytest.param(_reload(_apply), id="apply"), pytest.param(_reload(_mcp_rows), id="mcp reload")]


def _connector_with_env(env: str) -> str:
    """A manifest whose one connector holds a sub-service with the variables ``env``."""
    return (
        "connectors:\n  - connector:\n      id: probe\n      sub_services:\n        files:\n"
        f"          mcp_server:\n            command: x\n            env: {env}\n"
    )


_CONNECTOR_WITH_HOST = (
    "connectors:\n  - item: i\n    plugin: p\n    display_name: d\n    connector:\n      id: c\n"
    "      ways:\n        - id: w\n          label: l\n          credential:\n            kind: form\n"
    "            fields: []\n          hosts:\n            - {host}\n"
)
_MCP_ROW = (
    "mcp:\n  - title: {title}\n    config:\n      url: http://x\n      headers:\n        Authorization: {header}\n"
)
_ROW_TWICE = _MCP_ROW.format(title="a", header="x") + _MCP_ROW.format(title="a", header="x").removeprefix("mcp:\n")
_ROW_SHARED = (
    "mcp:\n  - title: a\n    config: &base\n      url: http://x\n      type: !ENV ${REFUSED_TYPE}\n"
    "  - title: b\n    config: &shared\n      <<: *base\n      headers:\n"
    "        Authorization: !ENV ${REFUSED_STORED}\n  - title: b\n    config: *shared\n"
)
_TAG = "holds a value its YAML tag does not take (ValueError)"
_NO_KEY = "Extra inputs are not permitted"
_BROKEN = {
    "field value": (f"mcp: {_STORED}\n", "mcp: Input should be a valid list"),
    "list item": (f"tools:\n  - {_STORED}\n", "tools.0: Input should be a valid dictionary"),
    "key": (f"tools:\n  - title: a\n    module: m\n    ? {_STORED}\n    : 1\n", f"tools.0: {_NO_KEY}"),
    "root key": (f"? {_STORED}\n: 1\n", _NO_KEY),
    "stored value with a type": ("api_tools: !ENV tag:yaml.org,2002:int ${REFUSED_STORED}\n", _TAG),
    "written type tag": (f"api_tools: !!int {_VALUE}\n", _TAG),
    "value of a model's rule": (
        f"default_routers: {_STORED}\n",
        "default_routers: Input should be 'all', 'api' or 'none'",
    ),
    "value of an include": (
        f"tools:\n  - title: a\n    module: m\n    include: {_STORED}\n",
        "tools.0.include: Input should be a valid list",
    ),
    "written key beside a marker's": (
        f"tools:\n  - ? {_STORED}\n    : 1\n    modle: m\n",
        "tools.0.title: Field required; tools.0.module: Field required; unknown field tools.0.modle",
    ),
    "written key of a map": (
        _connector_with_env("{HOME: /x, TOKEN: [1, 2]}"),
        "connectors.0.connector.sub_services.files.mcp_server.env.TOKEN: Input should be a valid string",
    ),
    "marker's key of a map": (
        _connector_with_env("{HOME: /x, ? !ENV '${REFUSED_STORED}' : [1, 2]}"),
        "connectors.0.connector.sub_services.files.mcp_server.env: the value is refused (string_type)",
    ),
    "missing field": (f"tools:\n  - title: {_STORED}\n", "tools.0.module: Field required"),
    "key twice": (f"title: {_VALUE}\ntitle: {_VALUE}2\n", "is not valid YAML at line 2, column 1"),
    "value a line quotes": (f"mcp: {{a: {_VALUE}\n  b: [\n", "is not valid YAML at line 2, column 4"),
    "unclosed quote": (f'a: "{_VALUE}\n', "is not valid YAML at line 2, column 1"),
    "alias": (f"mcp: *{_VALUE}\n", "is not valid YAML at line 1, column 6"),
    "unknown tag": (f"mcp: !{_VALUE} x\n", "is not valid YAML at line 1, column 6"),
    "variable's name a rule quotes": (
        f"mcp:\n  - title: a\n    config:\n      url: http://x\n      env:\n        ? {_STORED}\n        : x\n",
        "mcp.0.config: the value is refused (value_error)",
    ),
    "host template a rule quotes in part": (
        _CONNECTOR_WITH_HOST.format(host="!ENV ${REFUSED_HOST}"),
        "connectors.0: the value is refused (value_error)",
    ),
    "row's title twice beside a marker": (
        _MCP_ROW.format(title="a", header="x") + _MCP_ROW.format(title="a", header=_STORED).removeprefix("mcp:\n"),
        "manifest: duplicate title 'a' — each title must map to exactly one config row",
    ),
    "row's title twice beside a marker in a literal": (
        f"{_ROW_TWICE}default_routers: !ENV ${{REFUSED_ROUTERS}}\n",
        "manifest: duplicate title 'a' — each title must map to exactly one config row",
    ),
    "row's title twice beside a marker in a bool": (
        f"{_ROW_TWICE}api_tools:\n  enabled: !ENV ${{REFUSED_ENABLED}}\n",
        "manifest: duplicate title 'a' — each title must map to exactly one config row",
    ),
    "row's title twice, a marker in a merged block shared by an alias": (
        _ROW_SHARED,
        "manifest: duplicate title 'b' — each title must map to exactly one config row",
    ),
    "row's title a marker gave twice": (
        _MCP_ROW.format(title=_STORED, header="x") + _MCP_ROW.format(title=_STORED, header="x").removeprefix("mcp:\n"),
        "is not a valid manifest: the value is refused (value_error)",
    ),
}


@pytest.fixture
def told_without_the_value(
    manifest_path: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> Callable[[Callable[[Path], str], str, str], None]:
    """Asserts that ``door`` refuses the manifest ``text`` by ``named``, its output and its log without the value."""

    def check(door: Callable[[Path], str], text: str, named: str) -> None:
        manifest_path.write_text(text, encoding="utf-8")
        told = door(manifest_path)
        assert named in told
        written = capsys.readouterr()
        for output in (told, written.out, written.err, caplog.text):
            assert _VALUE not in output

    return check


@pytest.mark.usefixtures("starting_app")
@pytest.mark.parametrize("door", _DOORS)
@pytest.mark.parametrize(("text", "named"), _BROKEN.values(), ids=_BROKEN)
def test_a_refused_manifest_is_told_by_its_place_and_rule_at_every_door(
    told_without_the_value: Callable[..., None], door: Callable[[Path], str], text: str, named: str
) -> None:
    told_without_the_value(door, text, named)


@pytest.mark.parametrize("door", _RELOADS)
@pytest.mark.parametrize(("text", "named"), _BROKEN.values(), ids=_BROKEN)
def test_a_manifest_refused_at_a_reload_leaves_no_value_in_the_log_nor_in_the_answer(
    told_without_the_value: Callable[..., None], door: Callable[[Path], str], text: str, named: str
) -> None:
    told_without_the_value(door, text, named)


@pytest.mark.usefixtures("starting_app")
@pytest.mark.parametrize("door", _STARTS)
def test_a_start_on_a_list_or_a_key_written_twice_tells_no_value(
    manifest_path: Path, door: Callable[[Path], str]
) -> None:
    manifest_path.write_text(f"- {_VALUE}\n", encoding="utf-8")
    told = door(manifest_path)
    assert "Input should be a valid dictionary" in told
    assert _VALUE not in told

    manifest_path.write_text(f"mcp: []\napi_tools: {{include: [{_VALUE}], include: [{_VALUE}]}}\n", encoding="utf-8")
    told = door(manifest_path)
    assert "is not valid YAML at line 2" in told
    assert _VALUE not in told
