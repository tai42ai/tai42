"""Who chooses the connection of a call of a ``many`` connector's tool: its caller, or a preset made over it.

A preset presents its base's ``connection`` argument to its caller, unless it fixes it or makes its base's arguments
from an authored input: then the preset chooses. Its branches take the argument exactly where the preset does, and a
state binding of a run reads the choice in the run's input.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastmcp import Client
from tai42_contract.connectors.call import call_connection
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.connectors.models import ResolvedConnection
from tai42_contract.connectors.providers import ConnectorCardinality
from tai42_contract.retry import RetryLevel
from tai42_contract.states import StateAttach, StateBinding, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ClientToolError

from tai42_skeleton.app.instance import app
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools.binding import call_connection as call_connection_module
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.mcp_surface import clean_server
from .._fakes.resolved_connection import resolved_connection
from .._fakes.run_index_store import RecordingRunIndexStore
from .._fakes.states_facet_writes import RecordingStatesFacet
from .conftest import client_tool_handle
from .test_call_connection import _install, resolved

__all__ = ["resolved"]

pytestmark = pytest.mark.usefixtures(
    clean_server.__name__,
    "every_preset_has_an_owner",
    "preset_use_admitted",
    "preset_manager_restored",
    "door_context",
    "as_the_platform",
)

_TEXT = {"type": "object", "properties": {"text": {"type": "string"}}, "additionalProperties": False}

type Asked = list[tuple[str, str | None]]


@pytest.fixture
def asked(resolved: Asked, monkeypatch: pytest.MonkeyPatch) -> Asked:
    """Every resolution the calls ask for; the tools defined below are of the item whose connector is ``acme``."""
    monkeypatch.setattr(Manifest, "connector_of_module", lambda self, module: "acme" if module == __name__ else None)
    return resolved


async def _acme_send(text: str) -> str:
    """Send with the call's connection."""
    return f"{text}@{call_connection().id}"


async def _by_run_tool(name: str, arguments: dict[str, Any]) -> Any:
    return await app.tools.run_tool(name, arguments)


async def _by_handle(name: str, arguments: dict[str, Any]) -> Any:
    return await (await client_tool_handle(name)).invoke(arguments)


async def _by_the_mcp_edge(name: str, arguments: dict[str, Any]) -> Any:
    async with Client(app._fast_mcp) as client:
        return (await client.call_tool(name, arguments)).data


_DOORS: list[Callable[[str, dict[str, Any]], Awaitable[Any]]] = [_by_run_tool, _by_handle, _by_the_mcp_edge]


def _over_acme(
    body: Callable[[], Awaitable[None]], *, cardinality: ConnectorCardinality = "many", **preset: Any
) -> None:
    """Run ``body`` with the connector's tool ``acme_send`` and the preset ``sending`` over it, branched by ``exta``.

    ``preset`` is the preset's own fields, ``extensions`` taking the branch's place.
    """

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({"extensions_modules": ["tests.presets._ext_fixtures"]})):
            registry.reset_registry()
            _install(cardinality)
            try:
                app.tools.tool(force=True, name="acme_send")(_acme_send)
                fixed, extensions = preset.pop("fixed", {}), preset.pop("extensions", [["exta"]])
                await app.preset_manager.register("sending", "acme_send", fixed, extensions, "d", **preset)
                await body()
            finally:
                registry.reset_registry()

    asyncio.run(run())


async def _properties(name: str) -> set[str]:
    return set((await app.tools.get_tool(name)).parameters["properties"])


def test_a_branch_of_a_preset_over_a_one_connectors_tool_runs_on_the_callers_connection(asked: Asked) -> None:
    async def body() -> None:
        for call in _DOORS:
            assert await call("sending", {"text": "hi"}) == "hi@only-one"
            assert await call("sending_exta", {"text": "hi"}) == "hi@only-one|a"

    _over_acme(body, cardinality="one")
    assert asked == [("acme", None)] * 2 * len(_DOORS)


def test_a_preset_and_its_branch_take_the_connection_their_caller_chooses(asked: Asked) -> None:
    async def body() -> None:
        for name, answer in (("sending", "hi@c-2"), ("sending_exta", "hi@c-2|a")):
            assert await _properties(name) == {"text", "connection"}
            for call in _DOORS:
                assert await call(name, {"text": "hi", "connection": "c-2"}) == answer
        assert await app.tools.run_tool("sending_exta", {"text": "hi"}) == "hi@only-one|a"

    _over_acme(body)
    assert asked == [("acme", "c-2")] * 2 * len(_DOORS) + [("acme", None)]


@pytest.mark.parametrize(
    "preset",
    [
        {"fixed": {"connection": "c-9"}},
        {"fixed": {"connection": "c-9"}, "input_schema": _TEXT, "input_map": "{text: .text}"},
        {"input_schema": _TEXT, "input_map": '{text: .text, connection: "c-9"}'},
    ],
    ids=["fixed", "fixed-beside-a-map", "mapped"],
)
def test_a_preset_that_chooses_the_connection_runs_on_it_and_so_does_its_branch(
    preset: dict[str, Any], asked: Asked
) -> None:
    async def body() -> None:
        for name, answer in (("sending", "hi@c-9"), ("sending_exta", "hi@c-9|a")):
            assert await _properties(name) == {"text"}
            for call in _DOORS:
                assert await call(name, {"text": "hi"}) == answer

    _over_acme(body, **preset)
    assert asked == [("acme", "c-9")] * 2 * len(_DOORS)


def test_an_authored_input_named_connection_is_the_authors_own(asked: Asked) -> None:
    schema = {"type": "object", "properties": {"connection": {"type": "string"}}, "additionalProperties": False}

    async def body() -> None:
        for name, answer in (("sending", "hi@only-one"), ("sending_exta", "hi@only-one|a")):
            assert await app.tools.run_tool(name, {"connection": "hi"}) == answer

    _over_acme(body, input_schema=schema, input_map="{text: .connection}")
    assert asked == [("acme", None)] * 2


def test_a_preset_over_a_preset_runs_on_the_connection_the_inner_one_fixes(asked: Asked) -> None:
    async def body() -> None:
        await app.preset_manager.register("outer", "sending", {"text": "hey"}, [], "d")
        assert await _properties("outer") == set()
        assert await app.tools.run_tool("outer", {}) == "hey@c-9"

    _over_acme(body, fixed={"connection": "c-9"})
    assert asked == [("acme", "c-9")]


def test_a_preset_over_a_preset_fixes_the_connection_the_inner_one_presents(asked: Asked) -> None:
    async def body() -> None:
        await app.preset_manager.register("outer", "sending", {"connection": "c-7"}, [], "d")
        assert await app.tools.run_tool("outer", {"text": "hi"}) == "hi@c-7"

    _over_acme(body, extensions=[])
    assert asked == [("acme", "c-7")]


def test_the_run_row_records_the_connection_a_preset_fixes(asked: Asked, run_rows: list[Any]) -> None:
    async def body() -> None:
        await app.tools.run_tool("sending", {"text": "hi"})
        await app.tools.run_tool("sending_exta", {"text": "hi"})

    _over_acme(body, fixed={"connection": "c-9"})
    assert [row.connections for row in run_rows] == [[{"connection_id": "c-9", "shared": False}]] * 2


def test_a_refused_connection_of_a_preset_is_told_in_the_resolvers_words(
    asked: Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(
        connector_id: str, principal: str | None, connection: str | None = None, **_admitted: Any
    ) -> ResolvedConnection:
        raise ConnectionRefusedByResolverError(f"connection {connection} is not yours")

    monkeypatch.setattr(call_connection_module, "resolve_connection", refuse)

    async def body() -> None:
        with pytest.raises(ConnectionRefusedByResolverError, match=r"^connection c-9 is not yours$"):
            await _by_run_tool("sending", {"text": "hi"})
        with pytest.raises(ClientToolError, match=r"connection c-9 is not yours$"):
            await _by_handle("sending", {"text": "hi"})

    _over_acme(body, fixed={"connection": "c-9"})


def test_a_connection_a_preset_chooses_and_is_refused_is_asked_for_once_more(
    monkeypatch: pytest.MonkeyPatch, runs: RecordingRunIndexStore
) -> None:
    refusal = ConnectionRefusedByResolverError("the store did not answer")
    answers: list[Exception | None] = [refusal, None, refusal, refusal, refusal]
    monkeypatch.setattr(Manifest, "connector_of_module", lambda self, module: "acme" if module == __name__ else None)

    async def resolve(*_named: Any, **_admitted: Any) -> ResolvedConnection:
        answer = answers.pop(0)
        if answer is not None:
            raise answer
        return resolved_connection("c-9", "acme")

    monkeypatch.setattr(call_connection_module, "resolve_connection", resolve)

    async def body() -> None:
        assert await app.tools.run_tool("sending", {"text": "hi"}) == "hi@c-9"
        assert len(answers) == 3
        with pytest.raises(ConnectionRefusedByResolverError):
            await app.tools.run_tool("sending", {"text": "hi"})
        assert len(answers) == 1
        recorded = [(attempt["state"], attempt["retried"]) for attempt in runs.terminals[-1]["attempts"]]
        assert recorded == [("never_reached", True), ("never_reached", False)]
        with pytest.raises(ConnectionRefusedByResolverError):
            await app.tools.run_tool("sending", {"text": "hi"}, retry=RetryLevel.NEVER)
        assert answers == []

    _over_acme(body, extensions=[], fixed={"connection": "c-9"})


def test_a_connection_refused_inside_a_preset_s_base_leaves_the_tool_run(
    asked: Asked, runs: RecordingRunIndexStore
) -> None:
    acted: list[str] = []

    async def act_then_be_refused(text: str) -> None:
        """Act, then be refused a connection of its own."""
        acted.append(text)
        raise ConnectionRefusedByResolverError("connection c-1 is not yours")

    async def body() -> None:
        app.tools.tool(force=True)(act_then_be_refused)
        await app.preset_manager.register("acting", "act_then_be_refused", {"connection": "c-9"}, [], "d")
        with pytest.raises(ConnectionRefusedByResolverError):
            await app.tools.run_tool("acting", {"text": "hi"})
        assert acted == ["hi"]
        assert [attempt["state"] for attempt in runs.terminals[-1]["attempts"]] == ["ran"]

    _over_acme(body, extensions=[])


@pytest.mark.parametrize(
    ("preset", "refusal", "state", "attempts"),
    [
        ({"fixed": {"connection": "c-9"}}, ConnectionRefusedByResolverError, "not_known", 2),
        ({"input_schema": _TEXT, "input_map": "{text: 5}"}, ToolArgumentsRefusedError, "ran", 1),
    ],
    ids=["connection", "arguments"],
)
def test_an_extension_that_acts_and_whose_preset_is_then_refused_is_called_again_only_as_what_is_known_allows(
    preset: dict[str, Any],
    refusal: type[Exception],
    state: str,
    attempts: int,
    asked: Asked,
    runs: RecordingRunIndexStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if refusal is ConnectionRefusedByResolverError:

        async def refuse(*_named: Any, **_admitted: Any) -> ResolvedConnection:
            raise ConnectionRefusedByResolverError("connection c-9 is not yours")

        monkeypatch.setattr(call_connection_module, "resolve_connection", refuse)

    async def body() -> None:
        with pytest.raises(refusal):
            await app.tools.run_tool("sending_acting", {"text": "hi"})
        # The app imports its extensions' module anew.
        acts = sys.modules["tests.presets._ext_fixtures"].acts
        assert acts == ["sending"]
        assert [attempt["state"] for attempt in runs.terminals[-1]["attempts"]] == [state]

        acts.clear()
        with pytest.raises(refusal):
            await app.tools.run_tool("sending_acting", {"text": "hi"}, retry=RetryLevel.NOT_KNOWN)
        assert acts == ["sending"] * attempts
        assert [attempt["state"] for attempt in runs.terminals[-1]["attempts"]] == [state] * attempts

    _over_acme(body, extensions=[["acting"]], **preset)


def test_a_state_binding_reads_the_connection_the_caller_chose_before_and_after_the_run(
    asked: Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = '{target_kind: "tool", target_name: "t", kind: "thread", key: .connection}'
    update = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["on"], value: $input.connection}]'))
    binding = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=subject), updates=[update])]
    )
    states = RecordingStatesFacet()
    arguments = {"text": "hi", "connection": "c-2"}

    async def body() -> None:
        states.patch_onto(app._states_facet, monkeypatch)
        assert await app.tools.run_tool("sending", arguments) == "hi@c-2"

    _over_acme(body, extensions=[], state_binding=binding)
    assert states.applies == [("__custom__", [{"op": "set", "path": ["on"], "value": "c-2"}])]
    assert arguments == {"text": "hi", "connection": "c-2"}


def test_a_tool_that_takes_any_argument_is_not_handed_the_connection(asked: Asked) -> None:
    async def acme_any(**extra: str) -> str:
        """Answer what it is handed."""
        return f"{sorted(extra)}@{call_connection().id}"

    async def body() -> None:
        app.tools.tool(force=True)(acme_any)
        assert await app.tools.run_tool("acme_any", {"a": "1", "connection": "c-2"}) == "['a']@c-2"

    _over_acme(body, extensions=[])
    assert asked == [("acme", "c-2")]
