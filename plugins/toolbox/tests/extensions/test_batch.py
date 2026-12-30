"""Tests for the ``batch`` tool extension."""

import asyncio
import inspect
import sys
import typing
from datetime import UTC, datetime
from typing import Annotated, Any

import pytest
from fastmcp import Context
from fastmcp.dependencies import Depends
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as ArgumentsRefusedError
from fastmcp.tools import Tool
from pydantic import BaseModel, Field, ValidationError
from tai42_contract.extensions import ExtensionKind
from tai42_contract.interactions import CallerAskNoLanding, SuspendedInteraction, caller_ask_no_landing_outcome
from tai42_contract.secrets import SecretText
from tai42_contract.tools import ComposedToolRef, UndeclaredPauseError

import tai42_toolbox._internal.extensions.batch_executor as batch_executor
import tai42_toolbox.extensions.batch as batch_module
from tai42_toolbox._internal.extensions.batch_executor import (
    BatchMultiParkUnsupportedError,
    BatchSettings,
    execute_batch,
)
from tai42_toolbox.extensions.batch import batch
from tai42_toolbox.extensions.cache import cache

from . import _postponed_tool
from .conftest import FakeTools, capture_extensions


def _tool(n: int) -> int:
    return n


class _ConcurrencyProbe:
    """A tool runner that holds every call until ``cap`` calls run at once, then releases them all, and
    records the most calls that ran together in :attr:`max` (under a correct bound, exactly ``cap``)."""

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._current = 0
        self.max = 0
        self._gate = asyncio.Event()

    async def run_tool(self, key: str, arguments: dict[str, Any]) -> Any:
        self._current += 1
        self.max = max(self.max, self._current)
        if self._current >= self._cap:
            self._gate.set()
        await self._gate.wait()
        self._current -= 1
        return arguments["n"]


def test_registers_as_transformer_named_batch(capture_registration):
    assert capture_registration(batch_module) == [("batch", ExtensionKind.TRANSFORMER, False)]


def test_a_refused_argument_is_told_under_the_tools_name():
    branch = batch(_tool, "some-tool", "desc")
    with pytest.raises(ArgumentsRefusedError, match=r"call\[some_tool\]"):
        asyncio.run(Tool.from_function(branch).run({"params": 1}))


def test_batches_a_branch_over_a_postponed_annotation_tool():
    # The cache branch presents ``keep``'s string hints from makefun's namespace; batch
    # still types each item by the tool's own module.
    branch = cache(_postponed_tool.keep, "keep", "desc")

    item_model = _item_model(batch(branch, "keep_cache", "desc"))

    assert item_model.model_fields["payload"].annotation == dict[str, Any]


def test_the_tools_module_is_left_as_it_was():
    module = sys.modules[__name__]
    before = dict(vars(module))

    batch(_greet, "greet", "desc")

    assert vars(module) == before
    assert asyncio.run(_greet("Alice")) == "Hello Alice"


class GreetInput(BaseModel):
    who: str


async def _greet(who: str) -> str:
    return f"Hello {GreetInput(who=who).who}"


async def _greet_all(given: GreetInput) -> str:
    return given.who


def test_an_item_may_hold_a_class_named_as_its_own_model():
    branch = batch(_greet_all, "greet", "desc")

    item = _item_model(branch)
    assert item.__name__ == GreetInput.__name__
    assert item.model_fields["given"].annotation is GreetInput
    Tool.from_function(branch)


def test_composed_signature_is_concrete():
    params = list(inspect.signature(batch(_tool, "tool", "desc")).parameters.values())
    var_kinds = {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}

    assert params
    # A concrete makefun signature, never a bare ``(*args, **kwargs)`` — this is
    # what the apply site's transformer enforcement requires.
    assert not all(p.kind in var_kinds for p in params)
    assert {p.name for p in params} == {"params", "execution_mode", "max_concurrent", "fail_fast"}


def _open_tool(*, a: str, **extra: int) -> int:
    return len(extra)


def _item_model(branch: Any) -> Any:
    (item,) = typing.get_args(inspect.signature(branch).parameters["params"].annotation)
    return typing.get_args(item)[0]


def test_an_open_root_tools_items_keep_their_undeclared_keys():
    item = _item_model(batch(_open_tool, "open_tool", "desc"))

    assert item.model_validate({"a": "x", "k": 1}).model_dump() == {"a": "x", "k": 1}
    assert item.model_json_schema()["additionalProperties"] == {"type": "integer"}
    with pytest.raises(ValidationError):
        item.model_validate({"a": "x", "k": "s"})


def test_a_closed_tools_items_refuse_an_undeclared_key():
    item = _item_model(batch(_tool, "tool", "desc"))

    assert item.model_json_schema()["additionalProperties"] is False
    with pytest.raises(ValidationError) as excinfo:
        item.model_validate({"n": 1, "k": 1})
    assert [(error["type"], error["loc"]) for error in excinfo.value.errors()] == [("extra_forbidden", ("k",))]


def _two() -> int:
    return 2


def _injected_tool(n: int, ctx: Context, factor: int = Depends(_two), label: str = "") -> int:
    return n * factor


def test_an_item_has_no_field_for_what_the_server_injects():
    item_model = _item_model(batch(_injected_tool, "injected_tool", "desc"))

    assert {name: field.annotation for name, field in item_model.model_fields.items()} == {"n": int, "label": str}


def _unresolved_tool(n: int, factor: "_Nothing" = Depends(_two)) -> int:  # noqa: B008, F821  # pyright: ignore[reportUndefinedVariable]
    return n


def test_an_items_types_do_not_need_an_injected_hint_to_resolve():
    item_model = _item_model(batch(_unresolved_tool, "unresolved_tool", "desc"))

    assert {name: field.annotation for name, field in item_model.model_fields.items()} == {"n": int}


async def _search(
    query: Annotated[str, Field(alias="search-text")], limit: Annotated[int, Field(alias="max-results")] = 10
) -> str:
    return query * limit


def _record_runs(bind_fake_app) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        runs.append(arguments)
        return len(runs)

    bind_fake_app(FakeTools(run_tool=run_tool))
    return runs


def test_an_item_is_handed_on_as_the_caller_gave_it(bind_fake_app):
    runs = _record_runs(bind_fake_app)
    tool = Tool.from_function(batch(_search, "search", "desc"))
    items = [{"search-text": "a", "max-results": 3}, {"search-text": "b"}]

    asyncio.run(tool.run({"params": items}))

    assert runs == items


def test_an_item_keeps_the_mark_of_a_secret_argument():
    def sign_in(account: str, token: SecretText) -> str:
        return account

    branch = Tool.from_function(batch(sign_in, "sign_in", "desc"))

    item = branch.parameters["$defs"]["SignInInput"]["properties"]
    assert item["token"] == {"format": "password", "type": "string", "writeOnly": True}
    assert "writeOnly" not in item["account"]


def test_an_item_its_schema_refuses_runs_nothing(bind_fake_app):
    runs = _record_runs(bind_fake_app)
    tool = Tool.from_function(batch(_search, "search", "desc"))

    with pytest.raises(ArgumentsRefusedError):
        asyncio.run(tool.run({"params": [{"search-text": "a"}, {"query": "b"}]}))

    assert runs == []


def test_the_description_says_what_a_pause_answers():
    description = batch(_tool, "tool", "desc").__doc__

    assert (
        "If one item pauses, this call answers with that pause; once it is answered, "
        "the other items' results are not returned."
    ) in description


def _bind_counting_app(bind_fake_app) -> None:
    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if arguments.get("fail"):
            raise RuntimeError("boom")
        return arguments["n"]

    bind_fake_app(FakeTools(run_tool=run_tool))


def test_sequential_returns_results_in_order(bind_fake_app):
    _bind_counting_app(bind_fake_app)
    params = [{"n": 1}, {"n": 2}, {"n": 3}]
    results = asyncio.run(execute_batch("tool", params, execution_mode="sequential"))
    assert results == [1, 2, 3]


def test_parallel_returns_results_in_order(bind_fake_app):
    _bind_counting_app(bind_fake_app)
    params = [{"n": 1}, {"n": 2}, {"n": 3}]
    results = asyncio.run(execute_batch("tool", params, execution_mode="parallel", max_concurrent=2))
    assert results == [1, 2, 3]


def test_failing_item_raises_loudly(bind_fake_app):
    _bind_counting_app(bind_fake_app)
    params = [{"n": 1}, {"fail": True, "n": 2}, {"n": 3}]
    # fail_fast defaults True: a failing item raises loudly rather than returning
    # a short or None-padded list.
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(execute_batch("tool", params, execution_mode="sequential"))


def test_invalid_mode_raises(bind_fake_app):
    _bind_counting_app(bind_fake_app)
    with pytest.raises(RuntimeError, match="Unknown execution mode"):
        asyncio.run(execute_batch("tool", [], execution_mode="invalid"))  # type: ignore[arg-type]


def _bind_parking_app(bind_fake_app, minted: list[SuspendedInteraction] | None = None) -> None:
    # A body that carries ``park`` async-parks: its run_tool returns the SuspendedInteraction
    # SIGNAL (as a real parking tool-face does) rather than an ordinary result. The park's resume
    # owner rides ON the sentinel, so the batch must re-surface this exact object, not re-mint one.
    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if arguments.get("park"):
            sentinel = SuspendedInteraction(
                interaction_id=arguments["park"],
                expiry_at=datetime(2026, 6, 1, tzinfo=UTC),
                resume_owner="nested_driver_resume",
            )
            if minted is not None:
                minted.append(sentinel)
            return sentinel
        return arguments["n"]

    bind_fake_app(FakeTools(run_tool=run_tool))


@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_a_single_parked_body_propagates_the_sentinel(bind_fake_app, execution_mode):
    # One body parked: the batch parks AS A WHOLE, re-surfacing the sentinel verbatim so the
    # caller's park recognition fires — not a partial result list burying a hidden pause.
    minted: list[SuspendedInteraction] = []
    _bind_parking_app(bind_fake_app, minted)
    params = [{"n": 1}, {"park": "i-batch"}, {"n": 3}]
    result = asyncio.run(execute_batch("tool", params, execution_mode=execution_mode))
    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i-batch"
    # Propagated WHOLE: the SAME sentinel object survives (byte-identical), so its resume owner
    # rides through and the park stays claimable downstream.
    assert len(minted) == 1
    assert result is minted[0]
    assert result.resume_owner == "nested_driver_resume"


@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_two_parked_bodies_raise_multi_park_unsupported(bind_fake_app, execution_mode):
    # A batch is ONE tool call and surfaces ONE park signal: two-plus parks are unsupported and
    # raise loudly, naming the parked interactions, rather than silently corrupting.
    _bind_parking_app(bind_fake_app)
    params = [{"park": "i-a"}, {"n": 2}, {"park": "i-b"}]
    with pytest.raises(BatchMultiParkUnsupportedError) as excinfo:
        asyncio.run(execute_batch("tool", params, execution_mode=execution_mode))
    assert excinfo.value.interaction_ids == ["i-a", "i-b"]
    assert excinfo.value.tool_name == "tool"


def test_error_slots_never_trip_the_multi_park_guard(bind_fake_app):
    # The guard keys on the SENTINEL count only: errored bodies (error strings under
    # fail_fast=False) plus a single park propagate the ONE park, never a false multi-park.
    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if arguments.get("park"):
            return SuspendedInteraction(interaction_id=arguments["park"])
        if arguments.get("fail"):
            raise RuntimeError("boom")
        return arguments["n"]

    bind_fake_app(FakeTools(run_tool=run_tool))
    params = [{"fail": True, "n": 1}, {"park": "i-solo"}, {"fail": True, "n": 3}]
    result = asyncio.run(execute_batch("tool", params, execution_mode="sequential", fail_fast=False))
    assert isinstance(result, SuspendedInteraction)
    assert result.interaction_id == "i-solo"


@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_fail_fast_false_fills_the_slot_with_the_error(bind_fake_app, execution_mode):
    # With fail_fast off, a failing item's error string takes its slot, keeping the list length and order.
    _bind_counting_app(bind_fake_app)
    params = [{"n": 1}, {"fail": True, "n": 2}, {"n": 3}]
    results = asyncio.run(execute_batch("tool", params, execution_mode=execution_mode, fail_fast=False))
    assert results == [1, "The call failed: boom", 3]


@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_a_failure_with_no_words_still_says_it_failed_and_how(bind_fake_app, execution_mode):
    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        raise TimeoutError

    bind_fake_app(FakeTools(run_tool=run_tool))
    results = asyncio.run(execute_batch("tool", [{"n": 1}], execution_mode=execution_mode, fail_fast=False))
    assert results == ["The call failed: TimeoutError"]


def _bind_app_with_an_error_result(bind_fake_app) -> list[int]:
    ran: list[int] = []

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        ran.append(arguments["n"])
        if arguments["n"] == 2:
            return {"content": [{"type": "text", "text": "no such page"}], "isError": True}
        return arguments["n"]

    bind_fake_app(FakeTools(run_tool=run_tool))
    return ran


def test_fail_fast_stops_at_an_item_that_hands_back_an_error_result(bind_fake_app):
    ran = _bind_app_with_an_error_result(bind_fake_app)
    with pytest.raises(ToolError, match="no such page"):
        asyncio.run(execute_batch("tool", [{"n": 1}, {"n": 2}, {"n": 3}]))
    assert ran == [1, 2]


@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_fail_fast_false_fills_the_slot_of_an_error_result_with_its_words(bind_fake_app, execution_mode):
    _bind_app_with_an_error_result(bind_fake_app)
    params = [{"n": 1}, {"n": 2}, {"n": 3}]
    results = asyncio.run(execute_batch("tool", params, execution_mode=execution_mode, fail_fast=False))
    assert results == [1, "The call failed: no such page", 3]


@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_fail_fast_false_re_raises_an_undeclared_park(bind_fake_app, execution_mode):
    # An undeclared park is a registration fault, never an item error: it ends the batch under either mode.
    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if arguments.get("park"):
            raise UndeclaredPauseError(key)
        return arguments["n"]

    bind_fake_app(FakeTools(run_tool=run_tool))
    params = [{"n": 1}, {"park": True, "n": 2}, {"n": 3}]
    with pytest.raises(UndeclaredPauseError):
        asyncio.run(execute_batch("tool", params, execution_mode=execution_mode, fail_fast=False))


@pytest.mark.parametrize("fail_fast", [False, True])
@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_a_body_whose_caller_ask_cannot_land_ends_the_batch_with_the_signal(bind_fake_app, execution_mode, fail_fast):
    # A caller ask refused for want of a landing ends the run that asked: never a slot of the result.
    signal = CallerAskNoLanding("chat")

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if arguments.get("ask_caller"):
            raise signal
        return arguments["n"]

    bind_fake_app(FakeTools(run_tool=run_tool))
    params = [{"n": 1}, {"ask_caller": True, "n": 2}, {"n": 3}]
    with pytest.raises(CallerAskNoLanding) as excinfo:
        asyncio.run(execute_batch("tool", params, execution_mode=execution_mode, fail_fast=fail_fast))
    assert excinfo.value is signal
    assert str(excinfo.value) == caller_ask_no_landing_outcome("chat")["message"]


def test_parallel_rejects_non_positive_concurrency(bind_fake_app):
    # A concurrency cap below 1 is a caller error that must raise loudly, never
    # silently run unbounded or do nothing.
    _bind_counting_app(bind_fake_app)
    with pytest.raises(ValueError, match="positive integer"):
        asyncio.run(execute_batch("tool", [{"n": 1}], execution_mode="parallel", max_concurrent=0))


@pytest.mark.parametrize("execution_mode", ["sequential", "parallel"])
def test_over_limit_params_raises_naming_env_var(bind_fake_app, monkeypatch, execution_mode):
    # An over-cap param list is refused loudly in both modes before any tool runs, naming the env var.
    _bind_counting_app(bind_fake_app)
    monkeypatch.setattr(batch_executor, "batch_settings", lambda: BatchSettings(max_batch_size=2))
    params = [{"n": 1}, {"n": 2}, {"n": 3}]
    with pytest.raises(ValueError, match="BATCH_MAX_BATCH_SIZE"):
        asyncio.run(execute_batch("tool", params, execution_mode=execution_mode))


def test_unset_max_concurrent_never_exceeds_default(bind_fake_app, monkeypatch):
    # A parallel batch with no cap runs at most ``default_max_concurrent`` items, never a full fan-out.
    monkeypatch.setattr(
        batch_executor, "batch_settings", lambda: BatchSettings(default_max_concurrent=3, max_batch_size=100)
    )
    cap = 3
    probe = _ConcurrencyProbe(cap)
    bind_fake_app(FakeTools(run_tool=probe.run_tool))
    params = [{"n": i} for i in range(6)]

    async def main() -> list[Any] | SuspendedInteraction:
        return await asyncio.wait_for(execute_batch("tool", params, execution_mode="parallel"), timeout=5)

    results = asyncio.run(main())
    assert results == [0, 1, 2, 3, 4, 5]
    assert probe.max == cap


def test_explicit_max_concurrent_wins_over_default(bind_fake_app, monkeypatch):
    # An explicit ``max_concurrent`` overrides the default: with the default
    # forced to 1, an explicit cap of 3 still runs three items concurrently.
    monkeypatch.setattr(
        batch_executor, "batch_settings", lambda: BatchSettings(default_max_concurrent=1, max_batch_size=100)
    )
    cap = 3
    probe = _ConcurrencyProbe(cap)
    bind_fake_app(FakeTools(run_tool=probe.run_tool))
    params = [{"n": i} for i in range(3)]

    async def main() -> list[Any] | SuspendedInteraction:
        return await asyncio.wait_for(
            execute_batch("tool", params, execution_mode="parallel", max_concurrent=3), timeout=5
        )

    results = asyncio.run(main())
    assert results == [0, 1, 2]
    # All three overlapped — the explicit cap won over the default of 1 (which
    # would have serialized them and never let ``current`` reach 3).
    assert probe.max == cap


def test_parallel_empty_batch_returns_empty(bind_fake_app):
    # An empty parallel batch with no caller-supplied cap returns [] just as the
    # sequential path does — the default cap must not misfire the concurrency guard.
    _bind_counting_app(bind_fake_app)
    assert asyncio.run(execute_batch("tool", [], execution_mode="parallel")) == []


def test_parallel_fail_fast_cancels_in_flight_siblings(bind_fake_app):
    # Parallel + fail_fast=True: the first failure raises the original exception and any in-flight
    # sibling is cancelled rather than orphaned. Deterministic via events.
    fail_gate = asyncio.Event()
    sibling_running = asyncio.Event()
    sibling_outcome: dict[str, str] = {}

    async def run_tool(key: str, arguments: dict[str, Any]) -> Any:
        if arguments.get("sibling"):
            sibling_running.set()
            try:
                # Wait on a gate that is never set: the only way out is cancellation
                # once the failing sibling raises.
                await fail_gate.wait()
            except asyncio.CancelledError:
                sibling_outcome["state"] = "CANCELLED"
                raise
            sibling_outcome["state"] = "COMPLETED"
            return arguments["n"]
        if arguments.get("fail"):
            # Hold the failure until the sibling is confirmed running, so the
            # cancellation path is the one exercised.
            await sibling_running.wait()
            raise RuntimeError("boom")
        return arguments["n"]

    bind_fake_app(FakeTools(run_tool=run_tool))

    params = [{"sibling": True, "n": 1}, {"fail": True, "n": 2}]

    async def main() -> None:
        with pytest.raises(RuntimeError, match="boom"):
            await execute_batch("tool", params, execution_mode="parallel")
        # Asserted inside the running loop: the executor must cancel the sibling before re-raising
        # (loop teardown would otherwise cancel a leftover task and mask a missing fix).
        assert sibling_outcome.get("state") == "CANCELLED"

    asyncio.run(main())


def test_a_batched_call_names_the_tool_once_per_item_with_the_item():
    reads = capture_extensions(batch_module).tool_refs["batch"]
    assert reads is not None
    assert reads("measure", {"params": [{"n": 1}, {"n": 2}], "fail_fast": False}) == [
        ComposedToolRef(name="measure", site="params[0]", tool_kwargs={"n": 1}),
        ComposedToolRef(name="measure", site="params[1]", tool_kwargs={"n": 2}),
    ]
    assert reads("measure", {}) == reads("measure", {"params": None}) == []


@pytest.mark.parametrize(
    ("params", "refusal"),
    [("hidden", "params must be a list"), ([{"n": 1}, "hidden"], r"params\[1\] must be an object")],
)
def test_items_off_their_shape_are_refused_without_their_value(params: Any, refusal: str):
    reads = capture_extensions(batch_module).tool_refs["batch"]
    assert reads is not None
    with pytest.raises(ValueError, match=f"^{refusal}$"):
        reads("measure", {"params": params})
