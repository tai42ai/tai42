"""The three dispatching branch tools every backend offers, built once over its seams.

:func:`register_task_branches` registers the three BACKEND tool extensions. Each factory receives
``(func, name, description)`` and returns the branch, a tool bound alongside the original under the
name its binder composes:

- ``sync_task`` queues the call and waits for its result;
- ``async_task`` queues the call and replies with the job's id;
- ``schedule_task`` writes a recurring schedule firing the tool.

A branch's signature is the tool's own parameters widened with the branch's options (built with
makefun, so a tool caller sees real parameters). A task branch queues, and a schedule branch
stores, the tool's arguments as the JSON data of :func:`~tai42_kit.backend.job_arguments.job_arguments`.
A backend supplies only its seams: the :class:`~tai42_contract.backend.dispatch.TaskDoor` its
task branches queue through, and the
:class:`~tai42_contract.backend.schedule_store.ScheduleStore` its schedule branch writes through.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, Final

from makefun import create_function
from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backend.dispatch import TaskDoor, TaskWaitTimeoutError
from tai42_contract.backend.schedule_store import ScheduleStore
from tai42_contract.backend.scheduling import (
    SCHEDULE_CADENCE_ADAPTER,
    SCHEDULE_CADENCE_KEY,
    SCHEDULE_EXTENSION,
    SCHEDULE_NAME_KEY,
    ScheduleRecord,
)
from tai42_contract.extensions import ExtensionKind
from tai42_contract.retry import FailureState, note_failure_state
from tai42_contract.tools import ComposedToolRef, note_person_waited

from tai42_kit.backend.callback import prepare_backend_kwargs
from tai42_kit.backend.callback_run import CALLBACK_OPTION, CallbackSchema
from tai42_kit.backend.job_arguments import job_arguments
from tai42_kit.backend.job_context import assert_not_in_job, job_wait_key
from tai42_kit.backend.schedule_writes import check_cadence_supported, check_name_supported, written_ownership
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.task_options import (
    BACKEND_TASK_OPTS,
    SCHEDULE_OPTS,
    read_task_timing,
    split_task_options,
    take_callback,
)
from tai42_kit.backend.waiting_run import WaitingRun, waiting_run
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.data import failed_result, makefun_func_name
from tai42_kit.utils.lc.signature_util import add_signature_params
from tai42_kit.utils.schedule_subject import SCHEDULE_STAMPED_DOOR_OPTS, WAITING_RUN_ARG

#: The extension whose branch queues the call and waits for its result.
SYNC_TASK_EXTENSION: Final = "sync_task"
#: The extension whose branch queues the call and replies with the job's id.
ASYNC_TASK_EXTENSION: Final = "async_task"


def register_task_branches(
    door: TaskDoor[Any],
    schedules: ScheduleStore,
    settings: Callable[[], BackendDispatchSettings],
    label: str,
) -> None:
    """Register the sync, async and schedule branch extensions of one backend.

    ``settings`` is the backend's settings accessor, read at each dispatch (the tool-name
    argument, the sync wait's timeout). ``label`` is the backend's name, as a refusal names it.
    ``schedules`` is the backend's schedule store: the schedule branch writes through it, and reads
    a name already stored to make the write its owner's edit.
    """
    task_opts = {**BACKEND_TASK_OPTS, **door.task_opts}

    async def submit(
        func: Callable[..., Any],
        name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        waiting: WaitingRun | None = None,
    ) -> Any:
        """Prepare the job's kwargs, split the task options out of them, read their timing, and queue the job.

        ``waiting`` is the run that waits for the job, which carries it.
        """
        kwargs = await prepare_backend_kwargs(func, settings().tool_name_arg, name, kwargs)
        if waiting is not None:
            kwargs[WAITING_RUN_ARG] = waiting.model_dump(mode="json")
        options = split_task_options(kwargs, task_opts)
        callback = take_callback(options, kwargs)
        job_args, job_kwargs = job_arguments(args, kwargs)
        timing = read_task_timing(options)
        try:
            return await door.submit(tuple(job_args), job_kwargs, timing, callback)
        except Exception:
            # The queue may hold the job though its submit raised.
            note_failure_state(FailureState.NOT_KNOWN)
            raise

    def sync_task(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
        """Branch ``func``: queue the call and wait for its result.

        A failed job raises its failure as the backend retains it; an error result the tool
        handed back is returned as the error result it is; a job unfinished at the settings'
        ``task_timeout`` raises ``TimeoutError`` (the job is left running). Inside a job it raises
        ``RuntimeError`` and queues nothing: a job chains the next one with ``callback_kwargs``.
        """

        async def func_impl(*args: Any, **kwargs: Any) -> Any:
            assert_not_in_job(f"the {SYNC_TASK_EXTENSION} branch of '{name}'")
            handle = await submit(func, name, args, kwargs, waiting=waiting_run())
            timeout = settings().task_timeout
            try:
                return await _ended_job(door, handle, timeout)
            except TaskWaitTimeoutError as exc:
                raise TimeoutError(
                    f"Task {door.task_id(handle)} did not complete within {timeout} seconds; it may still be running."
                ) from exc

        sig = add_signature_params(func, task_opts, exclude_fastmcp_ctx=True)
        return _branch(func, name, sig, func_impl, description)

    def async_task(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
        """Branch ``func``: queue the call and reply with the job's id."""
        doc = f"Async version of '{name}'. Submits the task to a background queue."
        doc += f"\n\nOriginal Doc:\n{description}" if description else ""

        async def func_impl(*args: Any, **kwargs: Any) -> dict[str, Any]:
            handle = await submit(func, name, args, kwargs)
            return {"task_id": door.task_id(handle), "status": "submitted"}

        sig = add_signature_params(func, task_opts, exclude_fastmcp_ctx=True)
        return _branch(func, name, sig.replace(return_annotation=dict[str, Any]), func_impl, doc)

    tai42_app.extensions.extension(
        sync_task, kind=ExtensionKind.BACKEND, name=SYNC_TASK_EXTENSION, tool_refs=_follow_up_tool
    )
    tai42_app.extensions.extension(
        async_task, kind=ExtensionKind.BACKEND, name=ASYNC_TASK_EXTENSION, tool_refs=_follow_up_tool
    )
    _register_schedule_branch(schedules, settings, label)


async def _ended_job(door: TaskDoor[Any], handle: Any, timeout: float) -> Any:
    """The result of the job ``handle``, an error result as the error result it is; ``door.wait``'s raise otherwise.

    The wait of a failed, cut or unfinished job for a person is noted as the caller's own.
    """
    try:
        # The job's change may reload this process; the recorded wait keeps the reload from severing the caller.
        async with tai42_app.lifecycle.waiting_on_fleet_work():
            result = await door.wait(handle, timeout)
    except Exception:
        await _note_a_wait_for_a_person(door.task_id(handle))
        raise
    failed = failed_result(result)
    if failed is None:
        return result
    await _note_a_wait_for_a_person(door.task_id(handle))
    return failed


async def _note_a_wait_for_a_person(job_id: str) -> None:
    """Note that the call waiting for ``job_id`` waited for a person where the job did."""
    try:
        waited = await tai42_app.interactions.waited_under(job_wait_key(job_id))
    except Exception:
        # Unread, the job may have waited: a second job could ask again.
        await note_person_waited()
        raise
    if waited:
        await note_person_waited()


def _follow_up_tool(_extended_tool: str, kwargs: dict[str, Any]) -> list[ComposedToolRef]:
    """The follow-up tool a task branch's callback names, none where it gives no callback or one with no tool."""
    given = kwargs.get(CALLBACK_OPTION)
    if given is None:
        return []
    try:
        callback = CallbackSchema.model_validate(given)
    except ValidationError as exc:
        raise ValueError(f"{CALLBACK_OPTION}: {refusals_text(CallbackSchema, exc)}") from exc
    return [ComposedToolRef(name=callback.tool, site=f"{CALLBACK_OPTION}.tool")] if callback.tool else []


def _register_schedule_branch(
    schedules: ScheduleStore, settings: Callable[[], BackendDispatchSettings], label: str
) -> None:
    """Register the schedule branch extension, which writes through ``schedules`` and queues nothing."""

    def schedule_task(func: Callable[..., Any], name: str, description: str) -> Callable[..., Any]:
        """Branch ``func``: write a recurring schedule firing it."""
        doc = f"Scheduled version of '{name}'. Schedules the task to run later via a background queue."
        doc += f"\n\nOriginal Doc:\n{description}" if description else ""

        async def func_impl(*args: Any, **kwargs: Any) -> None:
            tool_name_arg = settings().tool_name_arg
            kwargs = await prepare_backend_kwargs(func, tool_name_arg, name, kwargs, scheduled=True)
            schedule_name = kwargs.pop(SCHEDULE_NAME_KEY, None)
            if not schedule_name:
                raise ValueError(f"{SCHEDULE_NAME_KEY} is required")
            check_name_supported(schedules, schedule_name, label)
            cadence = SCHEDULE_CADENCE_ADAPTER.validate_python(kwargs.pop(SCHEDULE_CADENCE_KEY))
            check_cadence_supported(schedules, cadence, label)
            # The record names the fired tool on its own; the writer stores it under the tool-name argument.
            del kwargs[tool_name_arg]
            job_args, job_kwargs = job_arguments(args, kwargs)
            async with written_ownership(schedules, schedule_name) as ownership:
                record = ScheduleRecord(
                    name=schedule_name,
                    target_kind="tool",
                    target_name=name,
                    args=job_args,
                    kwargs=job_kwargs,
                    cadence=cadence,
                    paused=False,
                    ownership=ownership,
                )
                await schedules.write(record)

        # The branch accepts its own options PLUS the reserved keys the create door stamps, or the tool
        # binding refuses the stamped dispatch as unexpected kwargs. The binding's plain key may be a
        # parameter of the tool's own, which then takes the stamp.
        own_params = inspect.signature(func).parameters
        stamped = {key: kind for key, kind in SCHEDULE_STAMPED_DOOR_OPTS.items() if key not in own_params}
        sig = add_signature_params(func, {**SCHEDULE_OPTS, **stamped}, exclude_fastmcp_ctx=True)
        return _branch(func, name, sig.replace(return_annotation=inspect.Signature.empty), func_impl, doc)

    tai42_app.extensions.extension(schedule_task, kind=ExtensionKind.BACKEND, name=SCHEDULE_EXTENSION)


def _branch(
    func: Callable[..., Any],
    name: str,
    sig: inspect.Signature,
    func_impl: Callable[..., Any],
    doc: str,
) -> Callable[..., Any]:
    """Compose the branch of the tool ``name`` presenting ``sig`` and running ``func_impl``.

    The function goes by the tool's name, which a refusal of its arguments shows the caller.
    """
    func_name = makefun_func_name(name)
    return create_function(
        func_signature=sig,
        func_impl=func_impl,
        func_name=func_name,
        qualname=func_name,
        module_name=func.__module__,
        doc=doc,
    )
