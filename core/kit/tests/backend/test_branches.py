"""The three branch tools a backend registers over its task door and its schedule writer."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp.exceptions import ValidationError as ArgumentsRefusedError
from fastmcp.tools import Tool
from mcp.types import CallToolResult, TextContent
from pydantic import SecretStr, TypeAdapter, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    SCHEDULE_CADENCE_KEY,
    SCHEDULE_EXTENSION,
    SCHEDULE_NAME_KEY,
    CallbackSchema,
    IntervalCadence,
    ScheduleOwnership,
    TaskRunCutError,
    TaskWaitTimeoutError,
    UnsupportedScheduleError,
)
from tai42_contract.errors import ErrorKind, error_kind, is_transport_error
from tai42_contract.extensions import ExtensionKind
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.secrets import SecretValue
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY
from tai42_contract.tools import (
    ComposedToolRef,
    FailureState,
    RetryLevel,
    RunDelivery,
    failure_state,
    failure_state_scope,
    note_person_waited,
    person_wait_scope,
    raised_state,
    run_delivery,
)

from tai42_kit.backend import (
    ASYNC_TASK_EXTENSION,
    BACKEND_TASK_OPTS,
    FOLLOW_UP_TOOL,
    SYNC_TASK_EXTENSION,
    register_task_branches,
)
from tai42_kit.backend.job_arguments import JobArgumentError
from tai42_kit.backend.job_context import running_job
from tai42_kit.backend.job_run import run_dispatched_tool
from tai42_kit.utils.data import json_schema_to_pydantic_model
from tai42_kit.utils.schedule_subject import (
    FOLLOW_UP_ARG,
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_STAMPED_DOOR_OPTS,
    SCHEDULE_STATE_BINDING_ARG,
    SCHEDULE_STATE_BINDING_REQUEST_KEY,
    WAITING_RUN_ARG,
    ReservedScheduleKeyError,
    platform_schedule_write,
)
from tai42_kit.utils.unset import UNSET

from .branch_fakes import BranchApp, BranchSettings, FakeTaskDoor
from .surface_fakes import OWNERSHIP, FakeStore

_HOURLY = {"kind": "interval", "every": 3600, "relative": False}
_TOOL_NAME_ARG = BranchSettings().tool_name_arg


async def sample_tool(x: int, note: str = "hi", count: Any = UNSET) -> dict[str, Any]:
    """Sample tool the branches are minted over."""
    return {"x": x, "note": note}


def plain_tool(a: int, b: str = "x") -> str:
    """A tool whose every default is plain JSON, as a listed schema needs."""
    return f"{a}-{b}"


@pytest.fixture
def app() -> Iterator[BranchApp]:
    fake = BranchApp()
    with tai42_app.bound(fake):
        yield fake


@pytest.fixture
def door(app: BranchApp) -> FakeTaskDoor:
    return FakeTaskDoor(result={"ran": True}, lifecycle=app.lifecycle)


@pytest.fixture
def writer() -> FakeStore:
    return FakeStore()


@pytest.fixture
def branch(app: BranchApp, door: FakeTaskDoor, writer: FakeStore) -> Callable[..., Callable[..., Any]]:
    """Register the branches over the fakes; return a minter of the named branch over ``sample_tool``."""
    register_task_branches(door, writer, BranchSettings, "acme")

    def mint(extension: str, tool: Callable[..., Any] = sample_tool) -> Callable[..., Any]:
        _kind, factory = app.extensions.registered[extension]
        return factory(tool, tool.__name__, "the doc")

    return mint


def test_the_three_branches_register_as_backend_extensions(app: BranchApp, door: FakeTaskDoor) -> None:
    register_task_branches(door, FakeStore(), BranchSettings, "acme")
    assert {name: kind for name, (kind, _f) in app.extensions.registered.items()} == {
        SYNC_TASK_EXTENSION: ExtensionKind.BACKEND,
        ASYNC_TASK_EXTENSION: ExtensionKind.BACKEND,
        SCHEDULE_EXTENSION: ExtensionKind.BACKEND,
    }


@pytest.mark.parametrize("extension", [SYNC_TASK_EXTENSION, ASYNC_TASK_EXTENSION])
def test_a_task_branch_takes_the_tools_parameters_plus_every_task_option(
    branch: Callable[..., Callable[..., Any]], extension: str
) -> None:
    minted = branch(extension)
    params = inspect.signature(minted).parameters
    assert set(params) == {"x", "note", "count", *BACKEND_TASK_OPTS, "priority"}
    assert params["countdown"].kind is inspect.Parameter.KEYWORD_ONLY


@pytest.mark.parametrize("extension", [SYNC_TASK_EXTENSION, ASYNC_TASK_EXTENSION, SCHEDULE_EXTENSION])
@pytest.mark.usefixtures("branch")
async def test_a_branch_refuses_a_wrong_argument_naming_the_tool(app: BranchApp, extension: str) -> None:
    _kind, factory = app.extensions.registered[extension]
    minted = Tool.from_function(factory(plain_tool, "plain-tool", ""), name="served")
    with pytest.raises(ArgumentsRefusedError, match=r"validation errors? for call\[plain_tool\]"):
        await minted.run({"a": "word"})


@pytest.mark.usefixtures("branch")
def test_a_task_branch_names_its_follow_up_tool_and_a_schedule_branch_names_none(app: BranchApp) -> None:
    assert set(app.extensions.tool_refs) == {SYNC_TASK_EXTENSION, ASYNC_TASK_EXTENSION}
    for reads in app.extensions.tool_refs.values():
        named = reads("sample_tool", {"x": 1, "callback_kwargs": {"tool": "follow_up"}})
        assert named == [ComposedToolRef(name="follow_up", site="callback_kwargs.tool")]
        for unnamed in ({"x": 1}, {"callback_kwargs": None}, {"callback_kwargs": {"expr": {"content": "."}}}):
            assert reads("sample_tool", unnamed) == []


@pytest.mark.usefixtures("branch")
def test_a_callback_off_its_shape_is_refused_without_its_value(app: BranchApp) -> None:
    with pytest.raises(ValueError, match=r"^callback_kwargs: ") as caught:
        app.extensions.tool_refs[ASYNC_TASK_EXTENSION]("sample_tool", {"callback_kwargs": {"tool": ["hidden"]}})
    assert "hidden" not in str(caught.value)


async def test_a_submit_hands_the_door_the_prepared_kwargs_the_options_and_the_callback(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    callback = {"tool": "follow_up"}
    await branch(ASYNC_TASK_EXTENSION)(3, countdown=9, eta=None, priority=2, callback_kwargs=callback)

    [submitted] = door.submitted
    # The composed branch hands every tool argument on by name.
    assert submitted.args == ()
    # The omitted ``count`` never ships; the tool name is stamped.
    assert submitted.kwargs == {
        "x": 3,
        "note": "hi",
        _TOOL_NAME_ARG: "sample_tool",
        FOLLOW_UP_ARG: {
            "tool": FOLLOW_UP_TOOL,
            "context": {"callback": CallbackSchema(tool="follow_up").model_dump(mode="json"), "queue": None},
            "run_delivery_id": None,
        },
    }
    # An option left ``None`` was not given; the door's own option rides with the platform's.
    assert submitted.options == {"countdown": 9, "priority": 2}
    assert isinstance(submitted.callback, CallbackSchema)
    assert submitted.callback.tool == "follow_up"


@pytest.mark.parametrize(("extension", "carries"), [(SYNC_TASK_EXTENSION, True), (ASYNC_TASK_EXTENSION, False)])
async def test_the_job_of_a_waited_branch_alone_carries_the_run_that_waits(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor, extension: str, carries: bool
) -> None:
    with run_delivery(RunDelivery("run-1", None)):
        await branch(extension)(1)

    [submitted] = door.submitted
    assert (WAITING_RUN_ARG in submitted.kwargs) is carries
    json.dumps(submitted.kwargs)


async def test_a_waited_branch_called_outside_any_run_carries_none(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    await branch(SYNC_TASK_EXTENSION)(1)

    assert WAITING_RUN_ARG not in door.submitted[0].kwargs


async def test_a_submit_hands_the_door_the_timing_options_read(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    await branch(ASYNC_TASK_EXTENSION)(1, eta="2030-01-02T03:04:05", countdown=9, expires="90")

    [submitted] = door.submitted
    assert submitted.options == {"eta": datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC), "expires": 90.0}


_SCHEMA_INPUT = json_schema_to_pydantic_model(
    {
        "type": "object",
        "properties": {
            "target": {
                "type": "object",
                "title": "Target",
                "properties": {"label": {"type": "string"}, "item-count": {"type": "integer", "default": 1}},
                "required": ["label"],
            }
        },
        "required": ["target"],
    },
    "InputModel",
)
_Target = _SCHEMA_INPUT.model_fields["target"].annotation


async def schema_tool(target: _Target) -> str:  # type: ignore[valid-type]
    """A tool whose parameter is a model built at run time from a JSON schema."""
    return target.label


async def test_a_submit_hands_the_door_a_schema_built_model_argument_as_json_data(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    await branch(ASYNC_TASK_EXTENSION, schema_tool)(target=_Target(label="a", **{"item-count": 3}))

    [submitted] = door.submitted
    # The model names no importable class, so it ships as its JSON form, keyed by its aliases.
    assert submitted.kwargs["target"] == {"label": "a", "item-count": 3}
    json.dumps(submitted.kwargs)
    # The worker's validation against the tool's signature gives the parameter its model back.
    assert TypeAdapter(_Target).validate_python(submitted.kwargs["target"]) == _Target(label="a", **{"item-count": 3})


async def test_the_schedule_branch_writes_a_schema_built_model_argument_as_json_data(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    with platform_schedule_write():
        await branch(SCHEDULE_EXTENSION, schema_tool)(
            target=_Target(label="a"), backend_schedule_name="nightly", backend_schedule=_HOURLY
        )

    [record] = writer.writes
    assert record.kwargs["target"] == {"label": "a", "item-count": 1}
    json.dumps(record.kwargs)


async def test_a_submit_refuses_an_argument_with_no_json_form_and_queues_nothing(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    with pytest.raises(JobArgumentError, match="'x' has no JSON form"):
        await branch(ASYNC_TASK_EXTENSION)(SecretValue(3))

    assert door.submitted == []


async def secret_tool(token: SecretStr) -> str:
    """A tool whose parameter is a pydantic secret."""
    return token.get_secret_value()


@pytest.mark.parametrize("extension", [SYNC_TASK_EXTENSION, ASYNC_TASK_EXTENSION])
async def test_a_task_branch_refuses_a_secret_its_json_form_would_mask_and_queues_nothing(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor, extension: str
) -> None:
    with pytest.raises(JobArgumentError, match="'token'"):
        await branch(extension, secret_tool)(token=SecretStr("hunter2"))

    assert door.submitted == []


async def test_the_schedule_branch_refuses_a_secret_its_json_form_would_mask_and_writes_nothing(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    with platform_schedule_write(), pytest.raises(JobArgumentError, match="'token'"):
        await branch(SCHEDULE_EXTENSION, secret_tool)(
            token=SecretStr("hunter2"), backend_schedule_name="nightly", backend_schedule=_HOURLY
        )

    assert writer.writes == []


async def test_a_submit_without_a_callback_hands_none(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    await branch(ASYNC_TASK_EXTENSION)(1)
    assert door.submitted[0].callback is None


def test_the_sync_branch_keeps_the_tools_description(branch: Callable[..., Callable[..., Any]]) -> None:
    assert branch(SYNC_TASK_EXTENSION).__doc__ == "the doc"


async def test_the_sync_branch_waits_for_the_result_as_fleet_work(
    app: BranchApp, branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    assert await branch(SYNC_TASK_EXTENSION)(3) == {"ran": True}
    assert door.waits == [(0, BranchSettings().task_timeout, True)]
    assert app.lifecycle.fleet_waits == 1
    assert not app.lifecycle.waiting_on_fleet


async def test_the_sync_branch_names_the_task_left_running_at_its_timeout(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    door.error = TaskWaitTimeoutError("still running")
    timeout = BranchSettings().task_timeout
    with pytest.raises(TimeoutError) as excinfo:
        await branch(SYNC_TASK_EXTENSION)(3)
    assert str(excinfo.value) == (f"Task task-0 did not complete within {timeout} seconds; it may still be running.")
    assert not isinstance(excinfo.value, TaskWaitTimeoutError)
    assert error_kind(excinfo.value) is ErrorKind.TIMED_OUT


async def test_the_sync_branch_of_a_cut_job_leaves_it_not_known_whether_the_tool_ran(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    door.error = TaskRunCutError("the worker died")
    with failure_state_scope():
        with pytest.raises(TaskRunCutError) as excinfo:
            await branch(SYNC_TASK_EXTENSION)(3)
        assert failure_state() is None
    state = raised_state(excinfo.value)
    assert (state, is_transport_error(excinfo.value)) == (FailureState.NOT_KNOWN, False)
    assert RetryLevel.NOT_KNOWN.admits(state)
    assert not RetryLevel.NEVER_REACHED.admits(state)


@pytest.mark.parametrize("extension", [SYNC_TASK_EXTENSION, ASYNC_TASK_EXTENSION])
async def test_a_job_whose_queueing_failed_may_have_been_queued(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor, extension: str
) -> None:
    door.submit_error = RuntimeError("the queue gave no reply")
    with failure_state_scope():
        with pytest.raises(RuntimeError, match=r"^the queue gave no reply$"):
            await branch(extension)(3)
        assert failure_state() is FailureState.NOT_KNOWN


async def test_a_job_refused_before_it_is_queued_has_no_state_noted(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    with failure_state_scope():
        with pytest.raises(JobArgumentError):
            await branch(SYNC_TASK_EXTENSION)(SecretValue(3))
        assert failure_state() is None
    assert door.submitted == []


async def test_the_sync_branch_raises_a_jobs_own_failure_as_it_is(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    failure = TimeoutError("the job's own timeout")
    door.error = failure
    with pytest.raises(TimeoutError) as excinfo:
        await branch(SYNC_TASK_EXTENSION)(3)
    assert excinfo.value is failure


async def test_the_sync_branch_answers_a_jobs_error_result_as_the_error_result_it_is(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    failed = CallToolResult(content=[TextContent(type="text", text="no such page")], isError=True)
    door.result = failed.model_dump(mode="json", by_alias=True)
    assert await branch(SYNC_TASK_EXTENSION)(3) == failed


@pytest.mark.parametrize("waited", [True, False])
@pytest.mark.parametrize(
    ("error", "raises"),
    [
        (RuntimeError("the tool failed"), RuntimeError),
        (TaskRunCutError("the worker died"), TaskRunCutError),
        (TaskWaitTimeoutError("still running"), TimeoutError),
    ],
    ids=["failed", "cut", "unfinished"],
)
async def test_the_call_of_a_job_that_waited_for_a_person_waited_for_one(
    app: BranchApp,
    branch: Callable[..., Callable[..., Any]],
    door: FakeTaskDoor,
    error: Exception,
    raises: type[Exception],
    waited: bool,
) -> None:
    door.error = error
    app.interactions.waited_keys = {"job:task-0" if waited else "job:task-1": 600}
    with person_wait_scope() as wait, pytest.raises(raises):
        await branch(SYNC_TASK_EXTENSION)(3)
    assert wait.waited is waited


async def test_the_call_of_a_job_that_waited_for_a_person_waited_for_one_where_its_result_is_an_error(
    app: BranchApp, branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    failed = CallToolResult(content=[TextContent(type="text", text="no such page")], isError=True)
    door.result = failed.model_dump(mode="json", by_alias=True)
    app.interactions.waited_keys = {"job:task-0": 600}
    with person_wait_scope() as wait:
        assert await branch(SYNC_TASK_EXTENSION)(3) == failed
    assert wait.waited


async def test_a_failed_job_whose_wait_for_a_person_cannot_be_read_may_have_waited(
    app: BranchApp,
    branch: Callable[..., Callable[..., Any]],
    door: FakeTaskDoor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unread(key: str) -> bool:
        raise ConnectionError("the store gave no reply")

    monkeypatch.setattr(app.interactions, "waited_under", unread)
    door.error = RuntimeError("the tool failed")
    with person_wait_scope() as wait, pytest.raises(ConnectionError) as excinfo:
        await branch(SYNC_TASK_EXTENSION)(3)
    assert wait.waited
    assert excinfo.value.__context__ is door.error


@pytest.mark.parametrize("waits", [True, False])
async def test_the_call_of_a_job_whose_tool_waited_for_a_person_and_failed_waited_for_one(
    app: BranchApp,
    branch: Callable[..., Callable[..., Any]],
    door: FakeTaskDoor,
    monkeypatch: pytest.MonkeyPatch,
    waits: bool,
) -> None:
    async def tool(_name: str, _kwargs: dict[str, Any]) -> None:
        if waits:
            await note_person_waited()
        raise RuntimeError("the tool failed")

    async def run_as_a_worker_does(handle: int, timeout: float) -> Any:
        job = dict(door.submitted[handle].kwargs)
        run = run_dispatched_tool(job, job_id=door.task_id(handle), settings=BranchSettings())
        return await asyncio.create_task(run, context=contextvars.Context())

    app.tools.reply = tool
    monkeypatch.setattr(door, "wait", run_as_a_worker_does)
    with person_wait_scope() as wait, pytest.raises(RuntimeError, match=r"^the tool failed$"):
        await branch(SYNC_TASK_EXTENSION)(3)
    assert wait.waited is waits


async def test_the_sync_branch_refuses_inside_a_job_and_queues_nothing(
    branch: Callable[..., Callable[..., Any]], door: FakeTaskDoor
) -> None:
    with running_job(), pytest.raises(RuntimeError, match=r"^the sync_task branch of 'sample_tool' cannot wait"):
        await branch(SYNC_TASK_EXTENSION)(3)
    assert door.submitted == []


async def test_the_async_branch_replies_with_the_task_id(branch: Callable[..., Callable[..., Any]]) -> None:
    minted = branch(ASYNC_TASK_EXTENSION)
    assert minted.__doc__ == (
        "Async version of 'sample_tool'. Submits the task to a background queue.\n\nOriginal Doc:\nthe doc"
    )
    assert await minted(1) == {"task_id": "task-0", "status": "submitted"}


@pytest.mark.parametrize("extension", [SYNC_TASK_EXTENSION, ASYNC_TASK_EXTENSION])
def test_a_task_branchs_listed_schema_annotates_the_callback_expressions(
    branch: Callable[..., Callable[..., Any]], extension: str
) -> None:
    parameters = Tool.from_function(branch(extension, plain_tool)).parameters
    callback_def = parameters["$defs"]["CallbackSchema"]["properties"]
    assert callback_def["condition"][EXPRESSION_ANNOTATION_KEY]["label"] == "condition"
    assert callback_def["expr"][EXPRESSION_ANNOTATION_KEY]["label"] == "expression"
    assert EXPRESSION_ANNOTATION_KEY not in callback_def["tool"]
    for name in (*BACKEND_TASK_OPTS, "a", "b"):
        assert EXPRESSION_ANNOTATION_KEY not in parameters["properties"][name]
    assert json.loads(json.dumps(parameters)) == parameters


def test_the_schedule_branch_takes_the_schedule_options_and_the_stamped_keys(
    branch: Callable[..., Callable[..., Any]],
) -> None:
    minted = branch(SCHEDULE_EXTENSION)
    params = inspect.signature(minted).parameters
    assert set(params) == {"x", "note", "count", SCHEDULE_NAME_KEY, SCHEDULE_CADENCE_KEY, *SCHEDULE_STAMPED_DOOR_OPTS}
    assert inspect.signature(minted).return_annotation is inspect.Signature.empty


async def test_the_schedule_branch_writes_one_running_record_naming_the_tool(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    contract = {"resume_expr": {"content": "."}}
    with platform_schedule_write():
        await branch(SCHEDULE_EXTENSION)(
            7,
            backend_schedule_name="nightly",
            backend_schedule=_HOURLY,
            **{
                SCHEDULE_RUNS_AS_ARG: "svc-key",
                SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
                SCHEDULE_CONTRACT_ARG: contract,
            },
        )

    [record] = writer.writes
    assert (record.name, record.target_kind, record.target_name, record.args, record.paused) == (
        "nightly",
        "tool",
        "sample_tool",
        [],
        False,
    )
    assert record.kwargs["x"] == 7
    assert record.cadence == IntervalCadence(every=3600.0)
    # The tool rides on the record alone; the create door's stamps ride in the kwargs.
    assert _TOOL_NAME_ARG not in record.kwargs
    assert "count" not in record.kwargs
    assert record.kwargs[SCHEDULE_RUNS_AS_ARG] == "svc-key"
    assert record.kwargs[SCHEDULE_RUNS_AS_FINGERPRINT_ARG] == "fp-1"
    assert record.kwargs[SCHEDULE_CONTRACT_ARG] == contract
    # The new record is owned by the acting principal, its ownership never a job kwarg.
    assert record.ownership == OWNERSHIP


async def test_the_schedule_branch_takes_the_create_door_s_state_binding_and_stores_it_for_the_fire(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    binding = {"states": [{"state": "status"}]}
    minted = Tool.from_function(branch(SCHEDULE_EXTENSION, plain_tool))
    with platform_schedule_write():
        await minted.run(
            {
                "a": 7,
                "backend_schedule_name": "nightly",
                "backend_schedule": _HOURLY,
                SCHEDULE_STATE_BINDING_REQUEST_KEY: binding,
            }
        )
    [record] = writer.writes
    assert record.kwargs == {"a": 7, "b": "x", SCHEDULE_STATE_BINDING_ARG: binding}


async def test_a_tool_with_a_state_binding_parameter_of_its_own_still_takes_a_schedule_branch(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    def binds(a: int, state_binding: dict[str, Any] | None = None) -> int:
        return a

    minted = branch(SCHEDULE_EXTENSION, binds)
    with platform_schedule_write():
        await minted(7, backend_schedule_name="nightly", backend_schedule=_HOURLY)
    [record] = writer.writes
    assert record.kwargs == {"a": 7}


async def test_the_schedule_branch_stores_a_new_name_owned_by_the_owner_the_write_decided(
    app: BranchApp, branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    app.ownership.acting = "dora"
    with platform_schedule_write():
        await branch(SCHEDULE_EXTENSION)(1, backend_schedule_name="s", backend_schedule=_HOURLY)
    [record] = writer.writes
    assert record.ownership == ScheduleOwnership(owner="dora", visibility="private", enabled=True, shared_with=None)


async def test_the_schedule_branch_over_a_stored_name_is_its_owner_s_edit_its_ownership_kept(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    shared = OWNERSHIP.model_copy(update={"visibility": "shared", "shared_with": "*"})
    writer.seed("s", ownership=shared)
    with platform_schedule_write():
        await branch(SCHEDULE_EXTENSION)(1, backend_schedule_name="s", backend_schedule=_HOURLY)
    assert writer.writes[0].ownership == shared


async def test_the_schedule_branch_never_writes_over_another_principal_s_schedule(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    writer.seed("s", ownership=OWNERSHIP.model_copy(update={"owner": "bob"}))
    with (
        platform_schedule_write(),
        pytest.raises(RecordOutOfReachError, match=r"^schedule s is not yours or does not exist$"),
    ):
        await branch(SCHEDULE_EXTENSION)(1, backend_schedule_name="s", backend_schedule=_HOURLY)
    assert writer.writes == []


async def test_the_schedule_branch_requires_a_name_and_a_valid_cadence(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    minted = branch(SCHEDULE_EXTENSION)
    with platform_schedule_write(), pytest.raises(ValueError, match="backend_schedule_name is required"):
        await minted(1, backend_schedule=_HOURLY)
    with platform_schedule_write(), pytest.raises(ValidationError):
        await minted(1, backend_schedule_name="nightly", backend_schedule={"type": "bogus"})
    assert writer.writes == []


async def test_the_schedule_branch_refuses_a_cadence_the_writer_cannot_honour(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    relative = {"kind": "interval", "every": 60, "relative": True}
    with (
        platform_schedule_write(),
        pytest.raises(
            UnsupportedScheduleError, match="the acme backend cannot fire this cadence: relative interval schedules"
        ),
    ):
        await branch(SCHEDULE_EXTENSION)(1, backend_schedule_name="s", backend_schedule=relative)
    assert writer.writes == []


async def test_the_schedule_branch_refuses_a_name_the_writer_cannot_hold(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    writer.refused_name = "my schedule"
    with (
        platform_schedule_write(),
        pytest.raises(UnsupportedScheduleError, match="the acme backend cannot hold a schedule named 'my schedule'"),
    ):
        await branch(SCHEDULE_EXTENSION)(1, backend_schedule_name="my schedule", backend_schedule=_HOURLY)
    assert writer.writes == []


async def test_the_schedule_branch_takes_a_relative_cadence_a_writer_honours(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    writer.fires_relative = True
    relative = {"kind": "interval", "every": 60, "relative": True}
    with platform_schedule_write():
        await branch(SCHEDULE_EXTENSION)(1, backend_schedule_name="s", backend_schedule=relative)
    assert writer.writes[0].cadence == IntervalCadence(every=60.0, relative=True)


async def test_the_schedule_branch_refuses_outside_the_create_door(
    branch: Callable[..., Callable[..., Any]], writer: FakeStore
) -> None:
    with pytest.raises(ReservedScheduleKeyError, match="not the platform's own schedule write"):
        await branch(SCHEDULE_EXTENSION)(1, backend_schedule_name="s", backend_schedule=_HOURLY)
    assert writer.writes == []


async def _tool_with_its_own_queue(queue: str) -> str:
    """A tool whose own parameter is named like a task option."""
    return queue


@pytest.mark.parametrize("extension", [SYNC_TASK_EXTENSION, ASYNC_TASK_EXTENSION])
def test_a_tool_owning_a_task_options_name_cannot_take_a_task_branch(
    branch: Callable[..., Callable[..., Any]], extension: str
) -> None:
    with pytest.raises(ValueError, match="duplicate parameter name: 'queue'"):
        branch(extension, _tool_with_its_own_queue)
