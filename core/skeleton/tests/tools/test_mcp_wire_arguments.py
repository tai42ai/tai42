"""The arguments a remote MCP tool call puts on the wire, and the span that records them.

The adapter validates the caller's arguments against the tool's declared input schema and
sends the validated dump: an object whose schema leaves ``additionalProperties`` absent
keeps every key the caller put in it, an object that declares it ``false`` refuses an
undeclared key with a validation error before anything is sent, every argument the caller
supplies is sent as validated (a value equal to its authored default included) while an
optional argument nobody supplies stays off the wire, an explicit null is sent where the
argument admits null and refused where it does not, and the call's span holds the
arguments as they went out. The root object is honoured the same way at every door the
bound tool is called through.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast
from unittest.mock import patch

import mcp.types
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as ArgumentsRefused
from pydantic_settings import SettingsConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.backend import CallbackSchema
from tai42_contract.backend.schedule_store import ScheduleStore
from tai42_contract.extensions import ExtensionKind
from tai42_contract.monitoring import MonitoringLevel, SpanKind
from tai42_contract.secrets import mask_secrets
from tai42_contract.tools import ClientToolError
from tai42_kit.backend import ASYNC_TASK_EXTENSION, BackendDispatchSettings, register_task_branches
from tai42_kit.backend.testing import RecordingFireInteractions
from tai42_kit.utils.unset import UNSET

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError, ToolInputRefusedError
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.monitoring import init_monitoring, reset_monitoring
from tai42_skeleton.tools.adapters.mcp_tool_to_func import mcp_tool_to_func

from .._fakes.mcp_surface import clean_server
from .._fakes.recording_monitoring import RecordingMonitoring
from .._fakes.remote_mcp_tool import WireClient, remote_tool, served, server_config, tool_result, wire

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


def _call(tool: mcp.types.Tool, client: WireClient, **kwargs: Any) -> Any:
    func = mcp_tool_to_func(server_config(), tool, name="probe", module="mod")
    with wire(client):
        return asyncio.run(func(**kwargs))


_STRICT = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}


@pytest.mark.parametrize(
    "object_schema",
    [{"type": "object"}, {"type": "object", "properties": {}}, {"type": "object", "properties": {"a": {}}}],
    ids=["bare-object", "empty-properties", "declared-property"],
)
def test_an_object_without_additional_properties_reaches_the_wire_whole(object_schema: dict[str, Any]) -> None:
    tool = remote_tool(
        {
            "type": "object",
            "properties": {"options": object_schema, "rows": {"type": "array", "items": object_schema}},
            "required": ["options"],
        }
    )
    client = WireClient(tool_result())
    caller = {"options": {"a": 1, "k": "v", "n": {"m": [1]}}, "rows": [{"a": 2, "k": "w"}]}
    _call(tool, client, **caller)
    assert client.sent == [caller]


def test_an_undeclared_key_under_additional_properties_false_is_refused_before_sending() -> None:
    tool = remote_tool({"type": "object", "properties": {"options": _STRICT}, "required": ["options"]})
    client = WireClient(tool_result())
    with pytest.raises(ToolInputRefusedError, match=r"^unknown field options\.k$"):
        _call(tool, client, options={"a": "x", "k": 1})
    assert client.sent == []


# -- the root object, through the doors ----------------------------------------

# Each root shape with the caller arguments it keeps and the ones it refuses; the bound
# tool advertises the root as open or closed as the remote schema declares it.
_OPEN = {"type": "object", "properties": {"a": {"type": "string"}}}
_BARE = {"type": "object"}
_MAP = {"type": "object", "additionalProperties": {"type": "string"}}
_MAP_ANY = {"type": "object", "additionalProperties": True}
_TYPED_OPEN = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": {"type": "integer"}}
_DECLARES_EXTRA = {"type": "object", "properties": {"extra": {"type": "string"}}}

_ROOTS = [
    pytest.param(_OPEN, {"a": "x", "k": 1}, id="no-additional-properties"),
    pytest.param(_BARE, {"k": 1}, id="bare-object"),
    pytest.param(_MAP, {"k": "v"}, id="typed-map"),
    pytest.param(_MAP_ANY, {"k": {"n": [1]}}, id="any-map"),
    pytest.param(_TYPED_OPEN, {"a": "x", "k": 1}, id="typed-extras"),
    pytest.param(_DECLARES_EXTRA, {"extra": "x", "k": 1}, id="declares-extra"),
]
_REFUSED = [
    pytest.param(_STRICT, {"a": "x", "k": 1}, id="additional-properties-false"),
    pytest.param(_MAP, {"k": 1}, id="typed-map"),
    pytest.param(_TYPED_OPEN, {"a": "x", "k": "s"}, id="typed-extras"),
]


async def _through_run_tool(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    async with served(input_schema, client) as name:
        return await app.tools.run_tool(name, arguments)


async def _through_the_mcp_edge(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    async with served(input_schema, client) as name, Client(app._fast_mcp) as mcp_client:
        return await mcp_client.call_tool(name, arguments)


_DOORS = [pytest.param(_through_run_tool, id="run_tool"), pytest.param(_through_the_mcp_edge, id="mcp-edge")]


@pytest.mark.parametrize("door", _DOORS)
@pytest.mark.parametrize(("input_schema", "arguments"), _ROOTS)
def test_an_open_root_sends_every_key_the_caller_gave(
    door: Any, input_schema: dict[str, Any], arguments: dict[str, Any]
) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(input_schema, client, arguments))
    assert client.sent == [arguments]


@pytest.mark.parametrize("door", _DOORS)
@pytest.mark.parametrize("prop", ["root", "arguments", "kwargs"])
def test_a_property_named_like_an_adapter_argument_reaches_the_wire(door: Any, prop: str) -> None:
    input_schema = {"type": "object", "properties": {prop: {"type": "string"}}, "required": [prop]}
    client = WireClient(tool_result())
    asyncio.run(door(input_schema, client, {prop: "x", "k": 1}))
    assert client.sent == [{prop: "x", "k": 1}]


@pytest.mark.parametrize("door", _DOORS)
@pytest.mark.parametrize(("input_schema", "arguments"), _REFUSED)
def test_a_key_the_root_does_not_admit_is_refused_before_sending(
    door: Any, input_schema: dict[str, Any], arguments: dict[str, Any]
) -> None:
    client = WireClient(tool_result())
    with pytest.raises((ToolError, ArgumentsRefused)):
        asyncio.run(door(input_schema, client, arguments))
    assert client.sent == []


@pytest.mark.parametrize(
    ("input_schema", "advertised_extra"),
    [
        pytest.param(_OPEN, None, id="no-additional-properties"),
        pytest.param(_BARE, None, id="bare-object"),
        pytest.param(_MAP, {"type": "string"}, id="typed-map"),
        pytest.param(_TYPED_OPEN, {"type": "integer"}, id="typed-extras"),
        pytest.param(_STRICT, False, id="additional-properties-false"),
    ],
)
def test_the_bound_tool_advertises_the_remote_roots_openness(
    input_schema: dict[str, Any], advertised_extra: Any
) -> None:
    async def advertised() -> dict[str, Any]:
        async with served(input_schema, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    parameters = asyncio.run(advertised())
    assert parameters.get("additionalProperties") == advertised_extra
    assert set(parameters.get("properties", {})) == set(input_schema.get("properties", {}))


# -- optional arguments: omitted, null, and advertised -------------------------

# ``tags`` may be omitted but admits no null; ``note`` may be omitted and admits null.
# Neither declares a default.
_OPTIONALS = {
    "type": "object",
    "properties": {
        "tags": {"type": "array", "items": {"type": "string"}},
        "note": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
}


@pytest.mark.parametrize("door", _DOORS)
def test_an_explicit_null_for_an_optional_nullable_argument_reaches_the_wire(door: Any) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(_OPTIONALS, client, {"note": None}))
    assert client.sent == [{"note": None}]


@pytest.mark.parametrize("door", _DOORS)
def test_a_null_for_an_optional_argument_that_admits_no_null_is_refused_before_sending(door: Any) -> None:
    client = WireClient(tool_result())
    with pytest.raises((ToolError, ArgumentsRefused)):
        asyncio.run(door(_OPTIONALS, client, {"tags": None}))
    assert client.sent == []


def test_the_bound_tool_advertises_its_optional_arguments_as_authored() -> None:
    async def advertised() -> dict[str, Any]:
        async with served(_OPTIONALS, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    parameters = asyncio.run(advertised())
    assert parameters["properties"] == {
        "tags": {"type": "array", "items": {"type": "string"}},
        "note": {"anyOf": [{"type": "string"}, {"type": "null"}]},
    }
    assert "required" not in parameters


def test_the_bound_tool_advertises_each_arguments_value_constraints() -> None:
    input_schema = {
        "type": "object",
        "properties": {"count": {"type": "integer", "minimum": 5}, "limit": {"type": "integer", "maximum": 9}},
        "required": ["count"],
        "additionalProperties": False,
    }

    async def advertised() -> dict[str, Any]:
        async with served(input_schema, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    assert asyncio.run(advertised())["properties"] == {
        "count": {"type": "integer", "minimum": 5},
        "limit": {"type": "integer", "maximum": 9},
    }


def test_the_bound_tool_advertises_what_the_server_said_of_each_argument() -> None:
    query = {"type": "string", "description": "Lucene syntax, not free text"}
    since = {"type": "string", "format": "date-time", "description": "The earliest entry", "default": "now"}
    input_schema = {"type": "object", "properties": {"query": query, "since": since}, "required": ["query"]}

    async def advertised() -> dict[str, Any]:
        async with served(input_schema, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    assert asyncio.run(advertised())["properties"] == {"query": query, "since": since}


def test_a_root_that_is_not_an_object_is_refused_at_bind() -> None:
    with pytest.raises(TaiValidationError, match="probe"):
        mcp_tool_to_func(
            server_config(), remote_tool({"type": "array", "items": {"type": "string"}}), name="probe", module="mod"
        )


# -- the call's span ----------------------------------------------------------


@pytest.fixture
def backend() -> Iterator[RecordingMonitoring]:
    reset_monitoring()
    backend = RecordingMonitoring()
    init_monitoring(backend)
    yield backend
    reset_monitoring()


# A tool whose wire arguments differ from the caller's: a numeric string is coerced to the
# declared integer.
_COERCING_TOOL = {
    "type": "object",
    "properties": {
        "count": {"type": "integer"},
        "size": {"type": "integer", "default": 3},
        "options": {"type": "object"},
    },
    "required": ["count"],
}


def test_the_call_span_records_the_arguments_as_sent(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    _call(remote_tool(_COERCING_TOOL), client, count="5", size=3, options={"k": "v"})

    (sent,) = client.sent
    assert sent == {"count": 5, "size": 3, "options": {"k": "v"}}
    (span,) = backend.writer.spans
    assert span["name"] == "mcp-call:probe"
    assert span["kind"] is SpanKind.TOOL
    assert span["input"] == sent
    assert span["span"].updates[-1]["output"] == {"done": True}
    assert span["span"].updates[-1]["level"] is None


def test_the_call_span_wraps_each_argument_the_server_marks_a_secret_and_the_server_gets_it(
    backend: RecordingMonitoring,
) -> None:
    backend.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    marking = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "key": {"type": "string", "writeOnly": True},
            "keys": {"type": "object", "additionalProperties": {"type": "string", "format": "password"}},
        },
    }
    given = {"name": "a", "key": "s3cr3t", "keys": {"A": "t0k3n"}}
    _call(remote_tool(marking), client, **given)

    assert client.sent == [given]
    (span,) = backend.writer.spans
    assert mask_secrets(span["input"]) == {"name": "a", "key": "[secret]", "keys": {"A": "[secret]"}}


def test_the_call_span_through_run_tool_records_every_key_sent(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    asyncio.run(_through_run_tool(_OPEN, client, {"a": "x", "k": 1}))

    (span,) = [s for s in backend.writer.spans if s["name"] == "mcp-call:probe"]
    assert span["input"] == client.sent[0] == {"a": "x", "k": 1}


def test_the_call_span_records_an_explicit_null_and_leaves_an_omitted_argument_out(
    backend: RecordingMonitoring,
) -> None:
    backend.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    _call(remote_tool(_OPTIONALS), client, note=None)

    assert client.sent == [{"note": None}]
    (span,) = backend.writer.spans
    assert span["input"] == {"note": None}


def test_an_error_result_marks_the_call_span(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = "trace-1"
    _call(remote_tool(_COERCING_TOOL), WireClient(tool_result("upstream failed", is_error=True)), count=1)

    (span,) = backend.writer.spans
    assert span["input"] == {"count": 1}
    assert span["span"].updates[-1]["level"] is MonitoringLevel.ERROR
    assert "upstream failed" in span["span"].updates[-1]["status_message"]


def test_a_raised_dispatch_failure_marks_the_call_span(backend: RecordingMonitoring) -> None:
    # A failure that is not a remote-call failure propagates out of the adapter.
    backend.writer.active_trace_id = "trace-1"

    async def _fails(*args: Any) -> Any:
        raise RuntimeError("local misconfiguration")

    with (
        patch("tai42_skeleton.tools.adapters.mcp_tool_to_func._dispatch_with_reconnect", new=_fails),
        pytest.raises(RuntimeError, match="local misconfiguration"),
    ):
        _call(remote_tool(_COERCING_TOOL), WireClient(tool_result()), count=1)

    (span,) = backend.writer.spans
    assert span["span"].updates[-1]["level"] is MonitoringLevel.ERROR
    assert span["span"].updates[-1]["status_message"] == "local misconfiguration"


def test_no_span_is_opened_outside_a_trace(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = None
    client = WireClient(tool_result())
    _call(remote_tool(_COERCING_TOOL), client, count=1)

    assert client.sent == [{"count": 1}]
    assert backend.writer.spans == []


def test_a_python_name_and_its_wire_name_together_are_refused_before_sending() -> None:
    input_schema = {"type": "object", "properties": {"a-b": {"type": "string"}}}
    client = WireClient(tool_result())
    with pytest.raises(TaiValidationError, match=r"'a_b' and 'a-b' both name the argument 'a-b'"):
        asyncio.run(_through_run_tool(input_schema, client, {"a_b": "x", "a-b": "y"}))
    assert client.sent == []


# -- an omitted optional argument, through the wrappers over the bound tool ----

# ``q`` is required, ``tags`` may be omitted and declares no default, ``size`` declares one.
_OMITTABLE_ARGUMENTS = {
    "type": "object",
    "properties": {
        "q": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "size": {"type": "integer", "default": 3},
    },
    "required": ["q"],
    "additionalProperties": False,
}


def _bound(input_schema: dict[str, Any]) -> Callable[..., Any]:
    return mcp_tool_to_func(server_config(), remote_tool(input_schema), name="probe", module="mod")


def test_the_bound_tool_signature_marks_every_omitted_optional_argument_unset() -> None:
    parameters = inspect.signature(_bound(_OMITTABLE_ARGUMENTS)).parameters
    assert parameters["q"].default is inspect.Parameter.empty
    assert parameters["tags"].default is UNSET
    assert parameters["size"].default is UNSET


def test_an_omitted_optional_argument_stays_off_the_wire_when_called_with_the_signature_defaults() -> None:
    client = WireClient(tool_result())
    func = _bound(_OMITTABLE_ARGUMENTS)
    with wire(client):
        asyncio.run(func(q="a"))
    assert client.sent == [{"q": "a"}]


def test_the_monitor_wrapper_records_no_key_for_an_omitted_optional_argument(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = None
    client = WireClient(tool_result())
    manifest = Manifest.model_validate({"extensions_modules": ["tai42_skeleton.extensions.builtin.monitor"]})

    async def run() -> None:
        async with app.app_context(manifest):
            monitored = app._extension_registry.get_extension("monitor")(_bound(_OMITTABLE_ARGUMENTS), "probe", "probe")
            with wire(client):
                await monitored(q="a")

    asyncio.run(run())

    (span,) = [s for s in backend.writer.spans if s["name"] == "probe"]
    assert span["input"] == {"args": (), "kwargs": {"q": "a"}}
    assert client.sent == [{"q": "a"}]


class _BranchSettings(BackendDispatchSettings):
    model_config = SettingsConfigDict(env_prefix="WIREBRANCH_")


@dataclass
class _RecordingDoor:
    """A task door recording the kwargs of every job submitted to it."""

    task_opts: Mapping[str, Any] = field(default_factory=dict)
    jobs: list[dict[str, Any]] = field(default_factory=list)

    async def submit(
        self, args: tuple[Any, ...], kwargs: dict[str, Any], options: dict[str, Any], callback: CallbackSchema | None
    ) -> int:
        self.jobs.append(kwargs)
        return len(self.jobs) - 1

    def task_id(self, handle: int) -> str:
        return f"task-{handle}"

    async def wait(self, handle: int, timeout: float) -> Any:
        raise AssertionError("the async branch never waits on its job")


class _UnusedScheduleStore:
    """The schedule store a task branch never reaches."""

    async def write(self, record: Any) -> None:
        raise AssertionError("no schedule is written")


class _Extensions:
    """The extensions facet, capturing each registered factory by name."""

    def __init__(self) -> None:
        self.factories: dict[str, Callable[..., Any]] = {}

    def extension(
        self, f: Callable[..., Any], *, kind: ExtensionKind, name: str, tool_refs: Any = None
    ) -> Callable[..., Any]:
        self.factories[name] = f
        return f


class _BranchApp:
    def __init__(self) -> None:
        self.extensions = _Extensions()
        self.interactions = RecordingFireInteractions()


def test_the_async_task_branch_queues_a_job_without_an_omitted_optional_argument() -> None:
    branch_app, door = _BranchApp(), _RecordingDoor()
    with tai42_app.bound(branch_app):
        register_task_branches(door, cast(ScheduleStore, _UnusedScheduleStore()), _BranchSettings, "acme")
        submit = branch_app.extensions.factories[ASYNC_TASK_EXTENSION](_bound(_OMITTABLE_ARGUMENTS), "probe", "probe")
        asyncio.run(submit(q="a"))

    (job,) = door.jobs
    assert {key: value for key, value in job.items() if not key.startswith("backend_")} == {"q": "a"}


# -- an authored default, through every door ----------------------------------

# ``cursor``'s default is the one a server advertises for ``cursor: str = None``: a null on a
# string. ``limit``'s default is a string on an integer. Neither fits its own type, so
# neither is advertised and no door fills it in.
_MISFIT_DEFAULTS = {
    "type": "object",
    "properties": {
        "q": {"type": "string"},
        "cursor": {"type": "string", "default": None},
        "limit": {"type": "integer", "default": "auto"},
    },
    "required": ["q"],
    "additionalProperties": False,
}


async def _through_a_client_tool(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    async with served(input_schema, client) as name:
        [handle] = await app.tools.get_client_tools([name])
        return await handle.invoke(arguments)


async def _through_a_preset(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    # A preset forwards the arguments its caller gave.
    async with served(input_schema, client) as name:
        await app.preset_manager.register("probe_preset", name, {}, [], "d")
        return await app.tools.run_tool("probe_preset", arguments)


_EVERY_DOOR = [
    *_DOORS,
    pytest.param(_through_a_client_tool, id="client-tool"),
    pytest.param(_through_a_preset, id="preset"),
]


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_an_omitted_argument_whose_authored_default_misfits_its_type_stays_off_the_wire(door: Any) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(_MISFIT_DEFAULTS, client, {"q": "a"}))
    assert client.sent == [{"q": "a"}]


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_a_value_other_than_the_authored_default_is_validated_and_sent(door: Any) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(_MISFIT_DEFAULTS, client, {"q": "a", "cursor": "c", "limit": 2}))
    assert client.sent == [{"q": "a", "cursor": "c", "limit": 2}]
    with pytest.raises((ToolError, ArgumentsRefused, ClientToolError)):
        asyncio.run(door(_MISFIT_DEFAULTS, client, {"q": "a", "limit": "x"}))
    assert len(client.sent) == 1


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_a_null_for_an_argument_whose_authored_null_default_misfits_its_type_is_refused(door: Any) -> None:
    client = WireClient(tool_result())
    with pytest.raises((ToolError, ArgumentsRefused, ClientToolError)):
        asyncio.run(door(_MISFIT_DEFAULTS, client, {"q": "a", "cursor": None}))
    assert client.sent == []


def test_the_bound_tool_advertises_no_authored_default_its_type_refuses() -> None:
    async def advertised() -> dict[str, Any]:
        async with served(_MISFIT_DEFAULTS, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    parameters = asyncio.run(advertised())
    assert parameters["properties"]["cursor"] == {"type": "string"}
    assert parameters["properties"]["limit"] == {"type": "integer"}
    assert parameters["required"] == ["q"]


# ``size`` declares a default its type admits; ``note`` admits null and declares it as its default.
_FITTING_DEFAULTS = {
    "type": "object",
    "properties": {
        "q": {"type": "string"},
        "size": {"type": "integer", "default": 3, "minimum": 1},
        "note": {"type": ["string", "null"], "default": None},
    },
    "required": ["q"],
    "additionalProperties": False,
}


def test_the_bound_tool_advertises_an_authored_default_its_type_admits() -> None:
    async def advertised() -> dict[str, Any]:
        async with served(_FITTING_DEFAULTS, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    parameters = asyncio.run(advertised())
    assert parameters["properties"]["size"] == {"type": "integer", "default": 3, "minimum": 1}
    assert parameters["properties"]["note"] == {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}
    assert parameters["required"] == ["q"]


def test_the_bound_tool_signature_leaves_an_authored_default_to_the_remote_tool() -> None:
    parameters = inspect.signature(_bound(_FITTING_DEFAULTS)).parameters
    assert parameters["size"].default is UNSET
    assert parameters["note"].default is UNSET


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_an_omitted_argument_with_an_authored_default_stays_off_the_wire(door: Any) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(_FITTING_DEFAULTS, client, {"q": "a"}))
    assert client.sent == [{"q": "a"}]


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_an_argument_given_equal_to_its_authored_default_is_sent(door: Any) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(_FITTING_DEFAULTS, client, {"q": "a", "size": 3, "note": None}))
    assert client.sent == [{"q": "a", "size": 3, "note": None}]


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_a_value_its_constraint_refuses_is_refused_for_an_argument_with_an_authored_default(door: Any) -> None:
    client = WireClient(tool_result())
    with pytest.raises((ToolError, ArgumentsRefused, ClientToolError)):
        asyncio.run(door(_FITTING_DEFAULTS, client, {"q": "a", "size": 0}))
    assert client.sent == []


# Authored defaults whose values validate into models: an object, an array of objects, and a
# ``$ref``'d object.
_OBJECT_DEFAULTS = {
    "type": "object",
    "properties": {
        "q": {"type": "string"},
        "ob": {"type": "object", "properties": {"x": {"type": "integer"}}, "default": {"x": 1}},
        "items": {
            "type": "array",
            "items": {"type": "object", "properties": {"x": {"type": "integer"}}},
            "default": [{"x": 1}],
        },
        "ref": {"$ref": "#/$defs/Pair", "default": {"k": "a"}},
    },
    "required": ["q"],
    "additionalProperties": False,
    "$defs": {"Pair": {"type": "object", "properties": {"k": {"type": "string"}}}},
}
_AT_THE_OBJECT_DEFAULTS = {"ob": {"x": 1}, "items": [{"x": 1}], "ref": {"k": "a"}}


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_an_omitted_argument_whose_authored_default_is_an_object_stays_off_the_wire(door: Any) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(_OBJECT_DEFAULTS, client, {"q": "a"}))
    assert client.sent == [{"q": "a"}]


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_an_argument_given_equal_to_its_object_default_is_sent(door: Any) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(_OBJECT_DEFAULTS, client, {"q": "a", **_AT_THE_OBJECT_DEFAULTS}))
    assert client.sent == [{"q": "a", **_AT_THE_OBJECT_DEFAULTS}]


@pytest.mark.usefixtures("preset_manager_restored")
@pytest.mark.parametrize("door", _EVERY_DOOR)
def test_an_argument_other_than_its_object_default_is_sent(door: Any) -> None:
    client = WireClient(tool_result())
    other = {"ob": {"x": 2}, "items": [{"x": 1}, {"x": 2}], "ref": {"k": "b"}}
    asyncio.run(door(_OBJECT_DEFAULTS, client, {"q": "a", **other}))
    assert client.sent == [{"q": "a", **other}]


def test_the_call_span_leaves_out_an_omitted_argument_whose_default_is_an_object(
    backend: RecordingMonitoring,
) -> None:
    backend.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    _call(remote_tool(_OBJECT_DEFAULTS), client, q="a")

    assert client.sent == [{"q": "a"}]
    (span,) = backend.writer.spans
    assert span["input"] == {"q": "a"}


def test_the_bound_tool_advertises_an_object_default_as_authored() -> None:
    async def advertised() -> dict[str, Any]:
        async with served(_OBJECT_DEFAULTS, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    properties = asyncio.run(advertised())["properties"]
    assert {name: properties[name]["default"] for name in _AT_THE_OBJECT_DEFAULTS} == _AT_THE_OBJECT_DEFAULTS


# -- a task branch over the bound tool, through the client-tool door -----------


def _bound_async_branch(door: _RecordingDoor) -> Callable[..., Any]:
    branch_app = _BranchApp()
    with tai42_app.bound(branch_app):
        register_task_branches(door, cast(ScheduleStore, _UnusedScheduleStore()), _BranchSettings, "acme")
    return branch_app.extensions.factories[ASYNC_TASK_EXTENSION](_bound(_OMITTABLE_ARGUMENTS), "probe", "probe")


async def _branch_through_run_tool(name: str, arguments: dict[str, Any]) -> Any:
    return await app.tools.run_tool(name, arguments)


async def _branch_through_a_client_tool(name: str, arguments: dict[str, Any]) -> Any:
    [handle] = await app.tools.get_client_tools([name])
    return await handle.invoke(arguments)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(_branch_through_run_tool, id="run_tool"),
        pytest.param(_branch_through_a_client_tool, id="client-tool"),
    ],
)
def test_a_task_branch_refuses_an_argument_its_tool_refuses_before_queueing(
    call: Callable[[str, dict[str, Any]], Any],
) -> None:
    door = _RecordingDoor()
    branch = _bound_async_branch(door)

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            app.tools.tool(force=True)(branch)
            with pytest.raises((ArgumentsRefused, ClientToolError)):
                await call(branch.__name__, {"q": "a", "tags": 5})
            assert door.jobs == []
            assert await call(branch.__name__, {"q": "a"}) == {"task_id": "task-0", "status": "submitted"}

    asyncio.run(run())

    (job,) = door.jobs
    assert "tags" not in job
    assert job["q"] == "a"
