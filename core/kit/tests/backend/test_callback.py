"""The shared backend callback glue: rendering, condition gating, expression
transform, the detached-run bracket, and kwarg preparation.

``callback_execution`` evaluates real jq through ``run_jq_first``, so the
empty-pipeline semantics (a condition emitting nothing skips; an expression
emitting nothing yields ``{}``) are exercised end to end against a fake app the
``tai42_app`` handle binds to for the test.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp import Context
from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.interactions import ResumeBuffered, ResumeHandedOff, SuspendedInteraction
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PRESET_KIND
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import AGENT_TEMPLATE_KIND
from tai42_contract.template import TemplatedText

from tai42_kit.backend import CallbackSchema, callback_execution, carry_forwarded_fire, prepare_backend_kwargs
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.presets import PresetGoneError
from tai42_kit.presets.testing import StoredPresets
from tai42_kit.settings.cache_registry import reset_all_settings
from tai42_kit.utils.data.jq_errors import JqBudgetExceededError, JqCompileError
from tai42_kit.utils.data.jq_library_testing import OwnerViews, provider_bound
from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.run_bound import run_bound
from tai42_kit.utils.schedule_subject import (
    FORWARDED_RECORD_FRAMES_ARG,
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    platform_schedule_write,
)
from tai42_kit.utils.unset import UNSET

from .job_fakes import FakeIdentityBindError, FakeJobInteractions, bound_identity

# The backend's dispatch settings the callback job runs under.
_SETTINGS = BackendDispatchSettings(task_timeout=90)

_FORWARDED = {
    FORWARDED_STATE_CONTEXT_ARG: {"door": "api", "candidates": None, "thread": "th-1", "actor": "alice"},
    SCHEDULE_RUNS_AS_ARG: "svc",
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
}


class _FakeResourceManager(StoredTemplates):
    """Renders as the stored templates do, recording the identity bound at each render."""

    def __init__(self) -> None:
        super().__init__()
        self.rendered_as: list[str | None] = []

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        self.rendered_as.append(bound_identity())
        return await super().render_templated_text(text, locales)


class _FakeTools:
    """Records each ``run_tool`` call, the detached-run flag, the seconds of the run's bound and the
    offload flag it was dispatched with."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.ran_as: list[str | None] = []
        self.detached_seen: list[bool] = []
        self.bounded_seen: list[float | None] = []
        self.offloads: list[bool] = []
        self.retries: list[Any] = []
        self.result: Any = "ran"

    async def run_tool(
        self,
        key: str,
        arguments: Any,
        *,
        offload_sync: bool = False,
        raise_failed_result: bool = False,
        retry: Any = None,
    ) -> Any:
        self.calls.append((key, arguments))
        self.ran_as.append(bound_identity())
        self.detached_seen.append(in_detached_run())
        bound = run_bound()
        self.bounded_seen.append(None if bound is None else round(bound.seconds_left()))
        self.offloads.append(offload_sync)
        self.retries.append(retry)
        return self.result


class _FakeApp:
    def __init__(self) -> None:
        self.storage = SimpleNamespace(resource_manager=_FakeResourceManager())
        self.tools = _FakeTools()
        self.interactions = FakeJobInteractions()
        self.presets = StoredPresets()
        # The app's job-admission door, entered by the run's ``dispatched_job``: admits nothing here.
        self.lifecycle = SimpleNamespace(admitted_job=nullcontext)


@pytest.fixture(autouse=True)
def bound_app():
    fake = _FakeApp()
    with tai42_app.bound(fake):
        yield fake


# -- prepare_backend_kwargs -------------------------------------------------


async def test_prepare_backend_kwargs_injects_tool_name() -> None:
    async def some_tool(a: int, b: str = "x") -> None: ...

    kwargs = await prepare_backend_kwargs(some_tool, "backend_tool_name", "some_tool", {"a": 1})
    assert kwargs == {"a": 1, "backend_tool_name": "some_tool"}


async def test_prepare_backend_kwargs_strips_fastmcp_context() -> None:
    async def some_tool(x: int, ctx: Context) -> int:
        return x

    kwargs = await prepare_backend_kwargs(some_tool, "backend_tool_name", "some_tool", {"x": 1, "ctx": object()})
    assert kwargs == {"x": 1, "backend_tool_name": "some_tool"}


async def test_prepare_backend_kwargs_drops_every_omitted_argument_and_keeps_none() -> None:
    async def some_tool(a: int, b: Any = UNSET, c: Any = None, d: int = 0) -> None: ...

    supplied = {"a": 1, "b": UNSET, "c": None, "d": 0}
    expected = {"a": 1, "c": None, "d": 0, "backend_tool_name": "some_tool"}
    assert await prepare_backend_kwargs(some_tool, "backend_tool_name", "some_tool", dict(supplied)) == expected
    with platform_schedule_write():
        scheduled = await prepare_backend_kwargs(
            some_tool, "backend_tool_name", "some_tool", dict(supplied), scheduled=True
        )
    assert scheduled == expected


# -- render methods ---------------------------------------------------------


async def test_rendered_fields_resolve_through_resource_manager(bound_app) -> None:
    inline = CallbackSchema(condition=TemplatedText(content=".ok"), expr=TemplatedText(content=".x"))
    assert await inline.rendered_condition() == ".ok"
    assert await inline.rendered_expr() == ".x"

    bound_app.storage.resource_manager.templates["cond-1"] = ". != null"
    by_id = CallbackSchema(condition=TemplatedText(id="cond-1"))
    assert await by_id.rendered_condition() == ". != null"

    empty = CallbackSchema()
    assert await empty.rendered_condition() == ""
    assert await empty.rendered_expr() == ""


# -- callback_execution -----------------------------------------------------


async def test_condition_pass_runs_tool_with_transformed_value(bound_app) -> None:
    callback = CallbackSchema(
        condition=TemplatedText(content=".ok"), expr=TemplatedText(content="{x: .value}"), tool="next"
    )
    out = await callback_execution({"ok": True, "value": 5}, callback, settings=_SETTINGS)
    assert out == "ran"
    assert bound_app.tools.calls == [("next", {"x": 5})]


async def test_condition_fail_returns_none(bound_app) -> None:
    callback = CallbackSchema(
        condition=TemplatedText(content=".ok"), expr=TemplatedText(content="{x: .value}"), tool="next"
    )
    out = await callback_execution({"ok": False, "value": 5}, callback, settings=_SETTINGS)
    assert out is None
    assert bound_app.tools.calls == []


async def test_condition_empty_pipeline_skips(bound_app) -> None:
    # A condition that evaluates to an EMPTY pipeline (emits nothing) skips the
    # callback (returns None) rather than crashing with an opaque RuntimeError.
    callback = CallbackSchema(
        condition=TemplatedText(content=".errors[] | select(.fatal)"),
        expr=TemplatedText(content="{x: .value}"),
        tool="next",
    )
    out = await callback_execution({"errors": [{"fatal": False}], "value": 5}, callback, settings=_SETTINGS)
    assert out is None
    assert bound_app.tools.calls == []


async def test_expr_empty_pipeline_yields_empty_mapping(bound_app) -> None:
    # An expr that evaluates to an EMPTY pipeline yields {} (default), passed to
    # the tool as {} — never the opaque RuntimeError.
    callback = CallbackSchema(
        condition=TemplatedText(content=".ok"), expr=TemplatedText(content=".errors[] | select(.fatal)"), tool="next"
    )
    out = await callback_execution({"ok": True, "errors": [{"fatal": False}]}, callback, settings=_SETTINGS)
    assert out == "ran"
    assert bound_app.tools.calls == [("next", {})]


async def test_without_tool_returns_expr_output(bound_app) -> None:
    callback = CallbackSchema(expr=TemplatedText(content="{doubled: (.value * 2)}"))
    out = await callback_execution({"value": 4}, callback, settings=_SETTINGS)
    assert out == {"doubled": 8}
    assert bound_app.tools.calls == []


async def test_without_expr_runs_tool_with_empty_args(bound_app) -> None:
    callback = CallbackSchema(tool="next")
    out = await callback_execution({"value": 4}, callback, settings=_SETTINGS)
    assert out == "ran"
    assert bound_app.tools.calls == [("next", {})]


@pytest.mark.parametrize("level", list(RetryLevel))
async def test_a_callback_runs_its_tool_at_its_retry_choice(bound_app, level: RetryLevel) -> None:
    await callback_execution({"value": 4}, CallbackSchema(tool="next", retry=level), settings=_SETTINGS)
    assert bound_app.tools.retries == [level]


async def test_callback_runs_tool_detached(bound_app) -> None:
    # A worker executes a dequeued callback with no live caller and under its job budget, so the
    # follow-up tool runs detached and bounded by the backend's ``task_timeout``; neither leaks past
    # the callback.
    callback = CallbackSchema(
        condition=TemplatedText(content=".ok"), expr=TemplatedText(content="{x: .value}"), tool="next"
    )
    await callback_execution({"ok": True, "value": 5}, callback, settings=_SETTINGS)
    assert bound_app.tools.detached_seen == [True]
    assert bound_app.tools.bounded_seen == [_SETTINGS.task_timeout]
    # A dequeued callback offloads a blocking sync tool off the worker's event loop.
    assert bound_app.tools.offloads == [True]
    assert in_detached_run() is False
    assert run_bound() is None


async def test_a_callback_is_cut_ahead_of_its_job_budget_whatever_its_expressions_took(bound_app, monkeypatch) -> None:
    # The budget of four seconds is cut half way; the condition's render takes half of the first half.
    render = bound_app.storage.resource_manager.render_templated_text
    left_at_cut: list[float] = []

    async def slow_render(text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        await asyncio.sleep(1)
        return await render(text, locales)

    async def hang(
        key: str, arguments: Any, *, offload_sync: bool = False, raise_failed_result: bool = False, retry: Any = None
    ) -> None:
        bound = run_bound()
        assert bound is not None
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            left_at_cut.append(started + 4 - loop.time())
            raise

    monkeypatch.setattr(bound_app.storage.resource_manager, "render_templated_text", slow_render)
    monkeypatch.setattr(bound_app.tools, "run_tool", hang)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(TimeoutError, match="exceeded its 4s time budget"):
        await callback_execution(
            {"ok": True},
            CallbackSchema(condition=TemplatedText(content=".ok"), tool="next"),
            settings=BackendDispatchSettings(task_timeout=4),
        )
    assert left_at_cut == [pytest.approx(2, abs=0.5)]


async def test_a_callback_whose_expression_takes_the_budget_is_cut_too(bound_app, monkeypatch) -> None:
    async def hang(text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        await asyncio.sleep(30)
        return ""

    monkeypatch.setattr(bound_app.storage.resource_manager, "render_templated_text", hang)
    with pytest.raises(TimeoutError, match="exceeded its 1s time budget"):
        await callback_execution(
            {}, CallbackSchema(expr=TemplatedText(content=".x")), settings=BackendDispatchSettings(task_timeout=1)
        )


async def test_callback_jq_eval_is_timeout_bounded(bound_app, monkeypatch) -> None:
    # The callback path evaluates jq through ``run_jq_first``, so a runaway condition is killed
    # in its worker at JQ_TIMEOUT_SECONDS and the author's JqBudgetExceededError is raised.
    monkeypatch.setenv("JQ_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    try:
        callback = CallbackSchema(
            condition=TemplatedText(content="last(range(1e18))"), expr=TemplatedText(content="{x: .value}"), tool="next"
        )
        with pytest.raises(JqBudgetExceededError, match=r"exceeded 0\.2s \(JQ_TIMEOUT_SECONDS\)"):
            await callback_execution({"ok": True, "value": 5}, callback, settings=_SETTINGS)
    finally:
        reset_all_settings()


@pytest.mark.parametrize(
    "park",
    [
        SuspendedInteraction(interaction_id="i-1", interaction_ids=["i-1"]),
        ResumeBuffered(remaining_ids=["i-1"]),
        ResumeHandedOff(),
    ],
    ids=lambda park: type(park).__name__,
)
async def test_a_job_that_paused_runs_no_callback_over_its_pause(bound_app, park: Any) -> None:
    callback = CallbackSchema(
        condition=TemplatedText(content="true"), expr=TemplatedText(content="{x: 1}"), tool="next"
    )
    assert await callback_execution(park, callback, settings=_SETTINGS) is None
    assert bound_app.tools.calls == []
    assert bound_app.interactions.binds == []


# -- the record frames a submitter runs under ride its task's job and the callback after it


async def test_a_task_s_job_carries_the_record_frames_of_its_submitter(bound_app) -> None:
    async def greet(m: str) -> None: ...

    frames = (RecordFrame(kind="preset", name="outer"), RecordFrame(kind="preset", name="inner"))
    with bound_app.interactions.record_frames_bound(frames):
        kwargs = await prepare_backend_kwargs(greet, "backend_tool_name", "greet", {"m": "hi"})
    assert kwargs[FORWARDED_RECORD_FRAMES_ARG] == [
        {"kind": "preset", "name": "outer"},
        {"kind": "preset", "name": "inner"},
    ]

    callback = CallbackSchema(tool="next")
    carry_forwarded_fire(callback, kwargs)
    assert callback.carried_kwargs == {FORWARDED_RECORD_FRAMES_ARG: kwargs[FORWARDED_RECORD_FRAMES_ARG]}


async def test_a_submit_under_no_record_stamps_no_frames(bound_app) -> None:
    async def greet(m: str) -> None: ...

    kwargs = await prepare_backend_kwargs(greet, "backend_tool_name", "greet", {"m": "hi"})
    assert kwargs == {"m": "hi", "backend_tool_name": "greet"}


async def test_a_schedule_s_job_carries_no_record_frames(bound_app) -> None:
    async def greet(m: str) -> None: ...

    frames = (RecordFrame(kind="preset", name="outer"),)
    with bound_app.interactions.record_frames_bound(frames), platform_schedule_write():
        kwargs = await prepare_backend_kwargs(greet, "backend_tool_name", "greet", {"m": "hi"}, scheduled=True)
    assert FORWARDED_RECORD_FRAMES_ARG not in kwargs


# -- carry_forwarded_fire: the task's identity and context onto the callback spec


def test_carry_forwarded_fire_of_a_task_carrying_neither_carries_nothing() -> None:
    callback = CallbackSchema(tool="next")
    carry_forwarded_fire(callback, {"text": "hi"})
    assert callback.carried_kwargs == {}


def test_carry_forwarded_fire_carries_the_task_s_identity_and_context_on_a_schema() -> None:
    # A task job carrying its submitter's identity and context carries both onto the callback schema so the
    # follow-up job runs as its task's job does.
    callback = CallbackSchema(tool="next")
    carry_forwarded_fire(callback, dict(_FORWARDED))
    assert callback.carried_kwargs == _FORWARDED


def test_carry_forwarded_fire_carries_them_on_a_raw_mapping() -> None:
    # Before it crosses the queue the spec is a plain mapping; the same keys are carried.
    callback: dict[str, Any] = {"tool": "next"}
    carry_forwarded_fire(callback, dict(_FORWARDED))
    assert callback["carried_kwargs"] == _FORWARDED


async def test_a_re_run_of_the_same_callback_spec_runs_as_its_carried_identity_again(bound_app) -> None:
    """A backend that retries a callback re-runs the spec object it was handed; the run leaves it intact."""
    pair = {SCHEDULE_RUNS_AS_ARG: "svc", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"}
    callback = CallbackSchema(tool="next", carried_kwargs=dict(pair))
    await callback_execution({"value": 1}, callback, settings=_SETTINGS)
    assert callback.carried_kwargs == pair
    await callback_execution({"value": 1}, callback, settings=_SETTINGS)
    assert bound_app.interactions.binds == [("continuation", "svc", "fp-1"), ("continuation", "svc", "fp-1")]


# -- callback_execution runs as its task's carried identity -----------------------------------


def _carrying_the_task(**fields: Any) -> CallbackSchema:
    return CallbackSchema(
        carried_kwargs={
            SCHEDULE_RUNS_AS_ARG: "svc",
            SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
        },
        **fields,
    )


async def test_a_callback_renders_its_condition_and_expression_and_runs_its_tool_as_the_carried_identity(
    bound_app,
) -> None:
    bound_app.interactions.gate_on = True
    bound_app.storage.resource_manager.templates.update({"cb/cond": ".value == 1", "cb/expr": "{v: .value}"})
    callback = _carrying_the_task(tool="next", condition=TemplatedText(id="cb/cond"), expr=TemplatedText(id="cb/expr"))
    await callback_execution({"value": 1}, callback, settings=_SETTINGS)
    assert bound_app.storage.resource_manager.rendered_as == ["svc", "svc"]
    assert bound_app.tools.ran_as == ["svc"]
    assert bound_app.tools.calls == [("next", {"v": 1})]
    assert bound_app.interactions.binds == [("continuation", "svc", "fp-1")]
    assert bound_identity() is None


async def test_a_callback_with_no_tool_renders_as_the_carried_identity(bound_app) -> None:
    bound_app.interactions.gate_on = True
    bound_app.storage.resource_manager.templates["cb/expr"] = "{v: .value}"
    callback = _carrying_the_task(expr=TemplatedText(id="cb/expr"))
    assert await callback_execution({"value": 2}, callback, settings=_SETTINGS) == {"v": 2}
    assert bound_app.storage.resource_manager.rendered_as == ["svc"]


async def test_a_callback_whose_identity_cannot_be_bound_renders_nothing(bound_app) -> None:
    bound_app.interactions.gate_on = True
    bound_app.interactions.unbindable.add("svc")
    callback = _carrying_the_task(tool="next", condition=TemplatedText(id="cb/cond"))
    with pytest.raises(FakeIdentityBindError, match="the continuation door's identity cannot be bound"):
        await callback_execution({"value": 1}, callback, settings=_SETTINGS)
    assert bound_app.storage.resource_manager.rendered_as == []
    assert bound_app.tools.calls == []


# -- the view of the jq library a callback's programs compose in ------------------------------


_CONDITION = TemplatedText(content="holds")
_EXPR = TemplatedText(content="{whose: whose}")
_FIXED = {"callback_kwargs": {"condition": {"content": "holds"}, "expr": {"content": "{whose: whose}"}}}


@pytest.fixture
def views() -> Iterator[OwnerViews]:
    alice = 'def holds: true; def whose: "alice\'s";'
    bob = 'def holds: true; def whose: "bob\'s";'
    with provider_bound(OwnerViews(alice=alice, bob=bob)) as provider:
        yield provider


def _under(*frames: RecordFrame, **fields: Any) -> CallbackSchema:
    carried = {FORWARDED_RECORD_FRAMES_ARG: [frame.model_dump(mode="json") for frame in frames]}
    return CallbackSchema(carried_kwargs=carried, **{"condition": _CONDITION, "expr": _EXPR, **fields})


_PRESET = RecordFrame(kind=PRESET_KIND.key, name="nightly")


@pytest.mark.usefixtures("acting_bob")
async def test_a_callback_no_preset_fixes_composes_in_the_view_of_the_account_its_job_acts_as(
    bound_app: _FakeApp, views: OwnerViews
) -> None:
    bound_app.presets.put("nightly", owner="alice", fixed_kwargs={"m": "hi"})
    assert await callback_execution({}, _under(), settings=_SETTINGS) == {"whose": "bob's"}
    assert await callback_execution({}, _under(_PRESET), settings=_SETTINGS) == {"whose": "bob's"}
    assert views.asked == ["bob"] * 4


@pytest.mark.usefixtures("acting_bob", "views")
async def test_a_callback_a_preset_fixes_composes_in_the_view_of_the_preset_s_owner(bound_app: _FakeApp) -> None:
    frames = (
        _PRESET,
        RecordFrame(kind=PRESET_KIND.key, name="inner"),
        RecordFrame(kind=AGENT_TEMPLATE_KIND.key, name="nightly"),
    )
    bound_app.presets.put("nightly", owner="alice", fixed_kwargs=_FIXED)
    bound_app.presets.put("inner", owner="carol", fixed_kwargs={"callback_kwargs": "no callback"})
    assert await callback_execution({}, _under(*frames), settings=_SETTINGS) == {"whose": "alice's"}
    assert acting_principal() == "bob"

    # The record is read as it stands at the job: the preset is another's now.
    bound_app.presets.put("nightly", owner="bob", fixed_kwargs=_FIXED)
    assert await callback_execution({}, _under(*frames), settings=_SETTINGS) == {"whose": "bob's"}


@pytest.mark.usefixtures("acting_bob")
async def test_each_text_of_a_callback_composes_in_the_view_of_whose_it_is(
    bound_app: _FakeApp, views: OwnerViews
) -> None:
    fixed = {"callback_kwargs": {"condition": {"content": "holds"}}}
    bound_app.presets.put("nightly", owner="alice", fixed_kwargs=fixed)
    assert await callback_execution({}, _under(_PRESET), settings=_SETTINGS) == {"whose": "bob's"}
    assert views.asked == ["alice", "bob"]


@pytest.mark.usefixtures("acting_bob")
async def test_a_caller_s_own_callback_reaches_no_def_of_the_preset_s_owner(bound_app: _FakeApp) -> None:
    bound_app.presets.put("nightly", owner="alice", fixed_kwargs=_FIXED)
    mine = _under(_PRESET, condition=None, expr=TemplatedText(content="whose | ascii_upcase"))
    with (
        provider_bound(OwnerViews(alice='def whose: "alice";')),
        pytest.raises(JqCompileError, match="whose/0 is not defined"),
    ):
        await callback_execution({}, mine, settings=_SETTINGS)


@pytest.mark.usefixtures("acting_bob", "views")
async def test_a_callback_under_a_preset_that_is_gone_is_refused_in_a_held_name_s_words(bound_app: _FakeApp) -> None:
    with pytest.raises(PresetGoneError, match=r"^preset nightly does not exist \(deleted\)$"):
        await callback_execution({}, _under(_PRESET, tool="next"), settings=_SETTINGS)
    assert bound_app.tools.calls == []
