"""Tests for the ``chain`` tool extension."""

import asyncio
import inspect
from typing import Annotated, Any

import pytest
from fastmcp import Context
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ValidationError
from fastmcp.tools import Tool
from mcp.types import CallToolResult, TextContent
from pydantic import Field
from tai42_contract.access_control import reset_acting_principal, set_acting_principal
from tai42_contract.extensions import ExtensionKind
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PRESET_KIND
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ComposedToolRef
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data import JqBudgetExceededError
from tai42_kit.utils.data.jq_library_testing import OwnerViews, provider_bound

import tai42_toolbox.extensions.chain as chain_module
from tai42_toolbox._internal.extensions.chain_executor import execute_chain
from tai42_toolbox.extensions.chain import chain

from .conftest import FakeTools, capture_extensions


def _tool(user_id: int) -> dict:
    return {"user_id": user_id}


def _measure_then_sink(received: dict[str, Any]) -> Any:
    """A tool runner serving ``measure`` (fixed readings) and ``sink`` (records its arguments into ``received``)."""

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if key == "measure":
            return {"readings": [3, 1, 2]}
        if key == "sink":
            received.update(arguments)
            return arguments
        raise AssertionError(f"unexpected tool {key}")

    return run_tool


def test_registers_as_transformer_named_chain(capture_registration):
    assert capture_registration(chain_module) == [("chain", ExtensionKind.TRANSFORMER, False)]


def test_a_refused_argument_is_told_under_the_tools_name():
    branch = chain(_tool, "some-tool", "desc")
    with pytest.raises(ValidationError, match=r"call\[some_tool\]"):
        asyncio.run(
            Tool.from_function(branch).run({"user_id": "x", "jq_expression": {"content": "."}, "next_tool_name": "t"})
        )


def test_composed_variants_listed_schema_annotates_the_jq_param():
    # The LISTED tool schema — the platform derives it from the composed callable
    # exactly as here (FastMCP ``Tool.from_function``) — must carry the
    # ``x-tai42-expression`` vendor annotation on ``jq_expression``: makefun
    # composition must not strip the ``Annotated`` parameter metadata. The
    # payload is pinned VERBATIM (it is the wire contract schema consumers read),
    # and the annotation must stay confined to the one jq-typed parameter.
    from fastmcp.tools import Tool

    properties = Tool.from_function(chain(_tool, "tool", "desc")).parameters["properties"]

    assert properties["jq_expression"]["$ref"] == "#/$defs/TemplatedText"
    assert properties["jq_expression"]["x-tai42-expression"] == {
        "language": "jq",
        "label": "expression",
        "blurb": "the first tool's raw output",
        "returns": "the second tool's kwargs object",
    }
    assert "x-tai42-expression" not in properties["next_tool_name"]
    assert "x-tai42-expression" not in properties["user_id"]


def test_composed_variants_listed_schema_is_otherwise_unchanged():
    # Byte-identity guard: apart from the one added vendor key, the composed
    # variant's listed schema must equal the schema of the same composition with
    # a PLAIN ``TemplatedText`` jq param — the annotation is additive-only.
    import inspect as _inspect
    import json

    from fastmcp.tools import Tool
    from makefun import create_function

    from tai42_toolbox._internal.extensions.signature import with_added_params

    branch = chain(_tool, "tool", "desc")
    annotated = Tool.from_function(branch).parameters

    plain_sig = with_added_params(
        _inspect.signature(_tool).replace(return_annotation=Any),
        _inspect.Parameter("jq_expression", _inspect.Parameter.KEYWORD_ONLY, annotation=TemplatedText),
        _inspect.Parameter("next_tool_name", _inspect.Parameter.KEYWORD_ONLY, annotation=str),
    )

    async def impl(*args: Any, **kwargs: Any):
        return None

    # Same composed docstring so FastMCP parses identical per-param descriptions
    # for both — the diff under test is the annotation alone.
    plain = Tool.from_function(
        create_function(func_signature=plain_sig, func_impl=impl, func_name="tool_chain", doc=branch.__doc__)
    ).parameters

    assert annotated["properties"]["jq_expression"].pop("x-tai42-expression")
    assert json.dumps(annotated, sort_keys=True) == json.dumps(plain, sort_keys=True)


def test_wraps_a_tool_ending_in_var_keyword():
    # The two control kwargs must be inserted before a trailing **kwargs so
    # signature construction stays valid for such tools.
    def tool(user_id: int, **kwargs: object) -> dict:
        return {"user_id": user_id}

    composed = inspect.signature(chain(tool, "tool", "desc"))
    names = list(composed.parameters)

    assert names[-1] == "kwargs"
    assert composed.parameters["jq_expression"].kind is inspect.Parameter.KEYWORD_ONLY
    assert composed.parameters["next_tool_name"].kind is inspect.Parameter.KEYWORD_ONLY


def test_composed_signature_is_concrete():
    params = list(inspect.signature(chain(_tool, "tool", "desc")).parameters.values())
    var_kinds = {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}

    assert not all(p.kind in var_kinds for p in params)
    # The wrapped tool's params plus the two chain controls.
    assert {p.name for p in params} == {"user_id", "jq_expression", "next_tool_name"}


async def _search(
    ctx: Context,
    query: Annotated[str, Field(alias="search-text")],
    factor: int = Depends(lambda: 2),
    language: str = None,  # pyright: ignore[reportArgumentType]  # noqa: RUF013
) -> str:
    return query


def _record_runs(bind_fake_app) -> list[tuple[str, dict[str, Any]]]:
    runs: list[tuple[str, dict[str, Any]]] = []

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        runs.append((key, arguments))
        return {}

    bind_fake_app(FakeTools(run_tool=run_tool))
    return runs


_CONTROLS = {"jq_expression": {"content": "{}"}, "next_tool_name": "next"}


def test_a_variant_presents_no_argument_the_server_injects():
    properties = Tool.from_function(chain(_search, "search", "desc")).parameters["properties"]

    assert set(properties) == {"search-text", "language", "jq_expression", "next_tool_name"}


@pytest.mark.parametrize("given", [{"search-text": "a"}, {"search-text": "a", "language": "en"}])
def test_the_first_tool_is_handed_the_arguments_the_caller_gave_and_no_other(bind_fake_app, given):
    runs = _record_runs(bind_fake_app)
    tool = Tool.from_function(chain(_search, "search", "desc"))

    asyncio.run(tool.run(given | _CONTROLS))

    assert runs == [("search", given), ("next", {})]


def test_the_undeclared_arguments_of_an_open_tool_are_handed_on(bind_fake_app):
    async def tool(user_id: int, **extra: object) -> dict:
        return {"user_id": user_id}

    runs = _record_runs(bind_fake_app)

    asyncio.run(
        chain(tool, "tool", "desc")(user_id=1, k="v", jq_expression=TemplatedText(content="{}"), next_tool_name="next")
    )

    assert runs == [("tool", {"user_id": 1, "k": "v"}), ("next", {})]


def test_the_description_says_what_a_failure_and_a_pause_answer():
    description = chain(_tool, "tool", "desc").__doc__

    assert (
        "If the original tool fails, this call ends with that failure and the second tool is not called." in description
    )
    assert (
        "If the original tool pauses, this call answers with that pause; once it is answered, "
        "the second tool is not called."
    ) in description


def test_a_first_tools_error_result_ends_the_chain_as_the_error_result_it_is(bind_fake_app):
    calls: list[str] = []
    failed = CallToolResult(content=[TextContent(type="text", text="no such page")], isError=True)

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        calls.append(key)
        return failed.model_dump(mode="json", by_alias=True)

    bind_fake_app(FakeTools(run_tool=run_tool))

    result = asyncio.run(
        execute_chain(
            tool_name="read_page",
            tool_arguments={},
            jq_expression=TemplatedText(content="{title: .title}"),
            next_tool_name="sink",
        )
    )

    assert result == failed
    assert calls == ["read_page"]


def test_a_second_tools_error_result_is_answered_as_the_error_result_it_is(bind_fake_app):
    failed = CallToolResult(content=[TextContent(type="text", text="no such page")], isError=True)

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        return {"title": "a"} if key == "read_page" else failed.model_dump(mode="json", by_alias=True)

    bind_fake_app(FakeTools(run_tool=run_tool))

    result = asyncio.run(
        execute_chain(
            tool_name="read_page",
            tool_arguments={},
            jq_expression=TemplatedText(content="{title: .title}"),
            next_tool_name="sink",
        )
    )

    assert result == failed


def test_chains_first_tool_through_jq_into_second(bind_fake_app):
    calls: list[tuple[str, dict[str, Any]]] = []

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        calls.append((key, arguments))
        if key == "get_user":
            return {"name": "Alice", "age": 30}
        if key == "greet":
            return {"greeting": f"Hello {arguments['name']}"}
        raise AssertionError(f"unexpected tool {key}")

    bind_fake_app(FakeTools(run_tool=run_tool))

    result = asyncio.run(
        execute_chain(
            tool_name="get_user",
            tool_arguments={"user_id": 1},
            jq_expression=TemplatedText(content="{name: .name}"),
            next_tool_name="greet",
        )
    )

    assert result == {"greeting": "Hello Alice"}
    assert calls == [("get_user", {"user_id": 1}), ("greet", {"name": "Alice"})]


def test_a_parked_first_stage_propagates_without_touching_jq_or_the_next_tool(bind_fake_app):
    # The first stage async-parks: its run_tool returns the SuspendedInteraction SIGNAL. The
    # chain must PROPAGATE it verbatim — never feed the sentinel into jq (which would fail to
    # read it as data) nor hand it to the second tool. The chain parks as a whole.
    from datetime import UTC, datetime

    from tai42_contract.interactions import SuspendedInteraction

    calls: list[str] = []
    # The park's resume owner (stamped when the ask parked) rides ON the sentinel, so a downstream
    # claimer still checks it owns it. The chain must re-surface this exact object, not re-mint one.
    parked = SuspendedInteraction(
        interaction_id="i-chain", expiry_at=datetime(2026, 6, 1, tzinfo=UTC), resume_owner="nested_driver_resume"
    )

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        calls.append(key)
        if key == "source":
            return parked
        raise AssertionError(f"the next tool must not run on a parked first stage; got {key}")

    bind_fake_app(FakeTools(run_tool=run_tool))

    result = asyncio.run(
        execute_chain(
            tool_name="source",
            tool_arguments={},
            # A jq expression that WOULD fault on a non-object input, proving jq was skipped.
            jq_expression=TemplatedText(content=".name"),
            next_tool_name="sink",
        )
    )

    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i-chain"
    # Propagated WHOLE: the SAME sentinel object survives (byte-identical), so its resume owner
    # rides through and the park stays claimable downstream.
    assert result is parked
    assert result.resume_owner == "nested_driver_resume"
    # Only the first stage ran; jq and the second tool were skipped.
    assert calls == ["source"]


def test_jq_expression_evaluates_off_loop_and_value_round_trips(bind_fake_app):
    # The jq expression is evaluated through the off-loop helper; a non-trivial transform must
    # compute the same result and reach the second tool intact.
    received: dict[str, Any] = {}
    run_tool = _measure_then_sink(received)

    bind_fake_app(FakeTools(run_tool=run_tool))

    result = asyncio.run(
        execute_chain(
            tool_name="measure",
            tool_arguments={},
            jq_expression=TemplatedText(content="{total: (.readings | add), count: (.readings | length)}"),
            next_tool_name="sink",
        )
    )

    assert result == {"total": 6, "count": 3}
    assert received == {"total": 6, "count": 3}


def test_jq_expression_by_id_renders_then_evaluates(bind_fake_app):
    # A by-id jq_expression is rendered through the bound resource manager to its jq program
    # IMMEDIATELY before it transforms the first tool's output.
    received: dict[str, Any] = {}
    run_tool = _measure_then_sink(received)

    bind_fake_app(FakeTools(run_tool=run_tool), {"chain-jq": "{total: (.readings | add)}"})

    result = asyncio.run(
        execute_chain(
            tool_name="measure",
            tool_arguments={},
            jq_expression=TemplatedText(id="chain-jq"),
            next_tool_name="sink",
        )
    )

    assert result == {"total": 6}
    assert received == {"total": 6}


def test_pathological_jq_expression_surfaces_timeout_through_chain(bind_fake_app, monkeypatch):
    # A runaway jq expression is killed in its worker at the JQ_TIMEOUT_SECONDS budget, which surfaces
    # as a loud JqBudgetExceededError through execute_chain; the second tool is never called.
    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if key == "source":
            return {"n": 1}
        raise AssertionError(f"second tool must not run; got {key}")

    bind_fake_app(FakeTools(run_tool=run_tool))

    monkeypatch.setenv("JQ_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    try:
        with pytest.raises(JqBudgetExceededError, match=r"exceeded 0\.2s \(JQ_TIMEOUT_SECONDS\)"):
            asyncio.run(
                execute_chain(
                    tool_name="source",
                    tool_arguments={},
                    jq_expression=TemplatedText(content="last(range(1e18))"),
                    next_tool_name="sink",
                )
            )
    finally:
        reset_all_settings()


class _RecordingTools:
    """A tools facet whose ``run_tool`` records the ``extras`` each step receives."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, extras: Any = None):
        self.calls.append((key, extras))
        return {"user_id": arguments.get("user_id", 0)} if key == "first" else {"ok": True}


def test_a_chain_step_runs_with_empty_extras(bind_fake_app):
    # The chain is a plain ``run_tool`` caller, not a door: it forwards no ``extras`` to a step, so each
    # stage starts with the platform's empty default. A step that inherited door extras would be a leak.
    tools = _RecordingTools()
    bind_fake_app(tools)

    result = asyncio.run(
        execute_chain(
            tool_name="first",
            tool_arguments={"user_id": 7},
            jq_expression=TemplatedText(content="{user_id: .user_id}"),
            next_tool_name="second",
        )
    )

    assert result == {"ok": True}
    # Both stages ran; neither received chain-injected extras.
    assert tools.calls == [("first", None), ("second", None)]


def test_a_caller_ask_in_a_step_surfaces_to_caller_at_the_chains_door(bind_fake_app):
    # A step tool that async-asks its CALLER returns a sentinel whose ``caller_interaction_ids`` mark the
    # caller-addressed asks. The chain propagates the sentinel verbatim, so the ``to="caller"`` asks reach
    # the chain's OWN caller — whose ``visit`` turns them into asks — never swallowed or re-minted here.
    from tai42_contract.interactions import SuspendedInteraction

    caller_ask = SuspendedInteraction(
        interaction_id="i-ask",
        resume_owner="chain_caller_resume",
        interaction_ids=["i-ask"],
        caller_interaction_ids=["i-ask"],
    )

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if key == "asker":
            return caller_ask
        raise AssertionError(f"the next tool must not run on a parked first stage; got {key}")

    bind_fake_app(FakeTools(run_tool=run_tool))

    result = asyncio.run(
        execute_chain(
            tool_name="asker",
            tool_arguments={},
            jq_expression=TemplatedText(content=".name"),
            next_tool_name="sink",
        )
    )

    # The SAME sentinel surfaces, its caller-ask marking intact for the chain's caller to visit.
    assert result is caller_ask
    assert result.caller_interaction_ids == ["i-ask"]


def test_a_chained_call_names_the_first_tool_with_its_arguments_and_the_next():
    reads = capture_extensions(chain_module).tool_refs["chain"]
    assert reads is not None
    first = ComposedToolRef(name="measure", site="the first call", tool_kwargs={"unit": "m"})
    given = {"unit": "m", "jq_expression": {"content": "."}, "next_tool_name": "sink"}
    assert reads("measure", given) == [first, ComposedToolRef(name="sink", site="next_tool_name")]
    assert reads("measure", {"unit": "m", "next_tool_name": None}) == [first]
    assert reads("measure", {"unit": "m"}) == [first]


@pytest.mark.parametrize("value", [["hidden"], ""])
def test_a_next_tool_that_is_no_name_is_refused_without_its_value(value: Any):
    reads = capture_extensions(chain_module).tool_refs["chain"]
    assert reads is not None
    with pytest.raises(ValueError, match=r"^next_tool_name must be the name of a tool$"):
        reads("measure", {"next_tool_name": value})


@pytest.mark.parametrize(
    ("given", "whose"), [("{whose: whose}", "alice's"), ("{whose: (whose)}", "bob's")], ids=["fixed", "the-caller-s"]
)
def test_the_expression_composes_in_the_view_of_whose_text_it_is(bind_fake_app, given: str, whose: str):
    received: dict[str, Any] = {}
    app = bind_fake_app(FakeTools(run_tool=_measure_then_sink(received)))
    app.presets.put("measured", owner="alice", fixed_kwargs={"jq_expression": {"content": "{whose: whose}"}})
    app.interactions.record_frames = (RecordFrame(kind=PRESET_KIND.key, name="measured"),)
    token = set_acting_principal("bob")
    try:
        with provider_bound(OwnerViews(alice='def whose: "alice\'s";', bob='def whose: "bob\'s";')):
            asyncio.run(execute_chain("measure", {}, TemplatedText(content=given), "sink"))
    finally:
        reset_acting_principal(token)
    assert received == {"whose": whose}
