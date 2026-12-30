"""No record a run leaves holds the value of an argument its tool's input schema marks a secret.

Each tool is called by a member and by a model. The records walked are every span with all it holds, the runs' rows and
the process log. The tool gets the value, and the thread of the model that gave it still holds it.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.connectors.providers import ConfigFieldSpec
from tai42_contract.hooks import HookParams
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.config.service import ConfigService
from tai42_skeleton.connectors.oauth.crypto import decrypt
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.service import connection_service
from tai42_skeleton.connectors.store.persistence import open_record
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.operations import config as config_operations
from tai42_skeleton.operations import variables as variable_operations

from .._fakes.hook_runs import MarkRecorder
from .._fakes.live_principals import every_owner_live
from .._fakes.mcp_surface import clean_server
from .._fakes.otel_monitoring import OtelSpanCapture
from .._fakes.ownership_check import every_role_reads_every_feature
from .._fakes.remote_mcp_tool import WireClient, bind_remote_tool, tool_result, wire
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from .._fakes.scripted_chat import answer
from ..config.fake_pipeline import FakeConfigStore, _service
from ..connectors._connections_pg import FakePg, wire_store
from ..connectors.conftest import form_way, install, make_form_http_descriptor
from ..operations.model_call._rig import DURABLE, RigStores, bind_rig_stores, on_the_platform
from ..variables._memory_store import MemoryVariables, install_memory_variables

pytestmark = [
    pytest.mark.usefixtures("door_context", "preset_use_admitted", "preset_manager_restored"),
    pytest.mark.usefixtures(clean_server.__name__),
]

_VALUE = "s3cr3t-probe"
_MANIFEST = {
    "api_tools": {"enabled": True},
    "routers_modules": [
        f"tai42_skeleton.routers.{name}" for name in ("variables", "connections", "config", "model_call")
    ],
    "default_routers": "none",
}
_VARIABLE = {"name": "API_KEY", "value": _VALUE, "secret": True}


@dataclass
class _Platform:
    """The platform's app, the stores its tools write to and the records its runs leave."""

    app: Any
    models: RigStores
    variables: MemoryVariables
    connections: FakePg
    config: FakeConfigStore
    runs: RecordingRunIndexStore
    spans: OtelSpanCapture
    log: pytest.LogCaptureFixture

    async def called(self, by: str, tool: str, arguments: dict[str, Any]) -> None:
        """Call ``tool`` as a member does, or have a model call it in its thread."""
        if by == "member":
            await self.app.tools.run_tool(tool, arguments)
            return
        self.models.script(answer(tool_calls=[{"id": "c1", "name": tool, "args": arguments}]), answer("done"))
        await self.model_called(tool)

    async def model_called(self, tool: str) -> None:
        """One turn of the model with ``tool`` in its thread."""
        thread = {"thread": "t", "checkpoint_provider": DURABLE}
        await self.app.tools.run_tool("model_call", {"input": {"text": "go"}, "tools": [tool], **thread})

    def span_texts(self) -> dict[str, str]:
        """Every finished span whole, its text by its name and place."""
        self.spans.writer.flush()
        finished = self.spans.exporter.get_finished_spans()
        return {f"{span.name} {n}": span.to_json() for n, span in enumerate(finished)}

    def holding(self, value: str) -> list[str]:
        """The records that hold ``value``: the spans by name, a run's row, a line of the log."""
        rows = {f"row {n}": repr(row) for n, row in enumerate([*self.runs.starts, *self.runs.terminals])}
        lines = {f"line {n}": f"{line.getMessage()} {line.exc_text}" for n, line in enumerate(self.log.records)}
        return [name for name, text in {**self.span_texts(), **rows, **lines}.items() if value in text]

    def thread_holds(self, value: str) -> bool:
        """Whether a model's stored thread holds ``value``."""
        return any(value in f"{s.storage!r}{s.blobs!r}{s.writes!r}" for s in self.models.savers.values())

    def assert_recorded(self, by: str) -> None:
        """No record holds the value, a span holds its placeholder, and only a model's thread holds the value."""
        assert self.holding(_VALUE) == []
        assert any(SECRET_PLACEHOLDER in text for text in self.span_texts().values())
        assert self.thread_holds(_VALUE) is (by == "model")


@pytest.fixture
async def platform(
    monkeypatch: pytest.MonkeyPatch, otel_monitoring: OtelSpanCapture, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[_Platform]:
    monkeypatch.setenv("CONNECTORS_KEK", base64.b64encode(bytes(range(32))).decode())
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    reset_all_settings()
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)

    async def one_name(principal: str) -> str:
        return principal

    async def listed(*_arguments: Any) -> None:
        """A connection's servers, asked for no listing."""

    monkeypatch.setattr(variable_operations, "shown_principal_name", one_name)
    monkeypatch.setattr(connection_service.start, "list_the_acts_entries", listed)
    caplog.set_level(logging.DEBUG)
    models, config = RigStores(), FakeConfigStore()
    bind_rig_stores(monkeypatch, models)
    monkeypatch.setattr(ConfigService, "from_app", classmethod(lambda cls: _service(config)[0]))
    monkeypatch.setattr(config_operations, "_stored_env", config.read_env)
    _, connections = wire_store(monkeypatch)
    variables = install_memory_variables(monkeypatch)
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    async with on_the_platform(monkeypatch, _MANIFEST) as app:
        field = ConfigFieldSpec(key="token", label="Token", target="header", secret=True)
        install(make_form_http_descriptor().model_copy(update={"ways": [form_way([field])]}))
        yield _Platform(app, models, variables, connections, config, runs, otel_monitoring, caplog)
    registry.reset_registry()


by_each = pytest.mark.parametrize("by", ["member", "model"])


@by_each
async def test_a_secret_variable_s_value(platform: _Platform, by: str) -> None:
    await platform.called(by, "create_variable", _VARIABLE)
    platform.assert_recorded(by)
    sealed = platform.variables["API_KEY"].sealed_value
    assert sealed is not None
    assert decrypt(sealed, aad="API_KEY") == _VALUE.encode()


@by_each
async def test_a_connection_s_field(platform: _Platform, by: str) -> None:
    arguments = {
        "connector_id": "httpsvc",
        "way": "key",
        "origin": "https://app.example.com",
        "fields": {"token": _VALUE},
    }
    await platform.called(by, "start_connect", arguments)
    platform.assert_recorded(by)
    (connection,) = platform.connections.rows
    assert open_record(platform.connections.held(connection)).config_values == {"token": SecretStr(_VALUE)}


@by_each
async def test_the_env_s_plain_and_secret_values(platform: _Platform, by: str) -> None:
    env = {"GREETING": "pl41n-probe", "API_KEY": _VALUE}
    await platform.called(by, "write_env", {"env": env, "secret_keys": ["API_KEY"]})
    platform.assert_recorded(by)
    assert platform.holding("pl41n-probe") == []
    assert env.items() <= platform.config.env.items()
    assert (await config_operations.read_env())["env"]["GREETING"] == "pl41n-probe"


@by_each
async def test_a_mounted_tool_s_argument(platform: _Platform, by: str) -> None:
    marked = {"type": "string", "writeOnly": True}
    name = bind_remote_tool({"type": "object", "properties": {"label": {"type": "string"}, "key": marked}})
    arguments = {"label": "a", "key": _VALUE}
    client = WireClient(tool_result())
    with wire(client):
        await platform.called(by, name, arguments)
    platform.assert_recorded(by)
    assert client.sent == [arguments]


async def test_a_fired_hook_s_argument(platform: _Platform, execution_gate_off: None) -> None:
    hook = HookParams(
        owner="alice",
        name="h",
        topic="t",
        target_kind="tool",
        target_name="create_variable",
        tool_kwargs={"name": "API_KEY", "secret": True},
    )
    await InMemoryHooksManager._run_hook(
        hook, {"event": 1}, {"value": _VALUE}, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
    )
    platform.assert_recorded("member")
    assert "API_KEY" in platform.variables


async def test_a_long_conversation_s_summary(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    await platform.called("model", "create_variable", _VARIABLE)
    monkeypatch.setenv("CONTEXT_OVERFLOW_METHODS", '["summarization"]')
    monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_TRIGGER_TOKENS", "10")
    monkeypatch.setenv("SUMMARIZATION_MIDDLEWARE_KEEP_MESSAGES", "1")
    reset_all_settings()
    model = platform.models.script(answer("the summary"), answer("done"))
    await platform.model_called("create_variable")
    assert _VALUE in model.sent[0][0].text
    platform.assert_recorded("model")
