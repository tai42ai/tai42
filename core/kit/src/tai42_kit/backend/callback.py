"""Callback glue — chain a follow-up tool after a backend task runs.

``callback_execution`` runs a task's callback over the task's result as a job of
its own. ``prepare_backend_kwargs`` strips the FastMCP context and every argument the caller
left out, and injects the tool name before a backend dispatch.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.interactions import ParkSignal

from tai42_kit.backend.callback_run import CallbackSchema, run_callback
from tai42_kit.backend.job_run import dispatched_job
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.utils.lc.signature_util import exclude_fastmcp_ctx_from_kwargs
from tai42_kit.utils.schedule_subject import (
    FORWARDED_RECORD_FRAMES_ARG,
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_STAMPED_DOOR_OPTS,
    SCHEDULE_STATE_BINDING_ARG,
    SCHEDULE_STATE_BINDING_REQUEST_KEY,
    assert_no_reserved_schedule_keys,
    assert_platform_schedule_write,
)
from tai42_kit.utils.state_context import current_state_context
from tai42_kit.utils.unset import without_unset


async def prepare_backend_kwargs(
    func: Callable[..., Any], tool_name_arg: str, tool_name: str, kwargs: dict[str, Any], *, scheduled: bool = False
) -> dict[str, Any]:
    """Prepare a backend dispatch's kwargs: strip the context, inject the tool name, stamp the door signals.

    Every argument whose value is the omitted-value marker
    (:data:`~tai42_kit.utils.unset.UNSET`) is dropped with the context, so no job carries it and
    the worker's tool applies its own default; every other value, ``None`` included, is kept.

    With ``scheduled=True`` the create door has already stamped the job's subject under
    :data:`SCHEDULE_SUBJECT_ARG` (one of :data:`SCHEDULE_STAMPED_DOOR_OPTS`, reaching this branch
    through the widened signature) so the worker fire can re-establish a ``schedule`` state context
    the worker fire otherwise lacks; ``kwargs["subject"]``, if present, is the tool's own
    argument and is forwarded untouched. A reserved top-level ``state_binding`` argument (the door
    binding the create door injected) is re-stamped under :data:`SCHEDULE_STATE_BINDING_ARG` and the
    raw key is POPPED — the binding must never reach the base tool, so the worker fire is its only
    reader (tools stay pure).

    With ``scheduled=False`` (a background task tool) any caller-supplied reserved schedule-door key is
    REFUSED first (:func:`assert_no_reserved_schedule_keys`) — a task tool's caller never supplies one,
    and the platform stamps the submitter's own only after this check, so a forged key can never ride
    the job to the worker's ``backend_fire`` pop. The submitter's bound identity, its deposited state
    context and the record frames it runs under are then stamped onto the job
    (:func:`_forward_submitter`), each when there is one, so the worker runs the job as the
    ``continuation`` door's run under them.

    The ``scheduled=True`` path instead PROVES it was entered through the create door
    (:func:`assert_platform_schedule_write`): that door refuses caller-supplied reserved keys and stamps
    the validated door signals this path carries, then dispatches the branch inside the platform's
    schedule write, so a second key-refusal here would reject the platform's own stamps. A caller who
    names the ``<tool>_schedule_task`` branch directly at the run-tool/MCP edge reaches this path
    outside it and is refused loudly, so a forged reserved key can never ride the job to the fire.
    """
    kwargs = without_unset(exclude_fastmcp_ctx_from_kwargs(func, kwargs))
    kwargs[tool_name_arg] = tool_name
    if scheduled:
        assert_platform_schedule_write()
        state_binding = kwargs.pop(SCHEDULE_STATE_BINDING_REQUEST_KEY, None)
        if state_binding is not None:
            kwargs[SCHEDULE_STATE_BINDING_ARG] = state_binding
        # The branch signature declares the create-door-stamped reserved keys so the dispatch
        # validates; makefun materialises any the create door did NOT stamp as ``None``. Drop those
        # absent Nones so only a real subject / firing identity / door contract rides to the worker's
        # ``backend_fire`` pop.
        for key in SCHEDULE_STAMPED_DOOR_OPTS:
            if kwargs.get(key) is None:
                kwargs.pop(key, None)
    else:
        assert_no_reserved_schedule_keys(kwargs)
        _forward_submitter(kwargs)
    return kwargs


def _forward_submitter(kwargs: dict[str, Any]) -> None:
    """Stamp the submitter's bound identity, state context and record frames onto ``kwargs``, each on its own.

    The identity rides as the ``(runs_as, fingerprint)`` pair the worker rebinds through the builder,
    the context whole, the frames outermost first; a submit with none of them stamps none.
    """
    context = current_state_context()
    if context is not None:
        kwargs[FORWARDED_STATE_CONTEXT_ARG] = context.model_dump(mode="json")
    identity = tai42_app.interactions.current_fire_identity()
    if identity is not None:
        kwargs[SCHEDULE_RUNS_AS_ARG], kwargs[SCHEDULE_RUNS_AS_FINGERPRINT_ARG] = identity
    frames = tai42_app.interactions.current_record_frames()
    if frames:
        kwargs[FORWARDED_RECORD_FRAMES_ARG] = [frame.model_dump(mode="json") for frame in frames]


def carry_forwarded_fire(callback: CallbackSchema | dict[str, Any], kwargs: dict[str, Any]) -> None:
    """Carry the task's forwarded identity, context and record frames onto its callback's spec.

    The callback runs as a SEPARATE job that receives only the predecessor's result and this spec, so
    what it needs rides on the spec's ``carried_kwargs``: the identity, the state context and the
    record frames the task's job carries (:func:`_forward_submitter`), each when there is one, so the follow-up runs as
    the task's job does. Each enqueue path calls this once with its popped
    ``callback_kwargs`` option — a :class:`CallbackSchema` or the raw mapping the spec is before it
    crosses the queue as JSON.
    """
    carried: dict[str, Any] = {
        key: kwargs[key]
        for key in (
            FORWARDED_STATE_CONTEXT_ARG,
            FORWARDED_RECORD_FRAMES_ARG,
            SCHEDULE_RUNS_AS_ARG,
            SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
        )
        if key in kwargs
    }
    if isinstance(callback, CallbackSchema):
        callback.carried_kwargs = carried
    else:
        callback["carried_kwargs"] = carried


async def callback_execution(result: Any, callback: CallbackSchema, *, settings: BackendDispatchSettings) -> Any:
    """Run ``callback`` over ``result``, the result of the job it is chained to, as a dispatched job.

    ``settings`` are the backend's dispatch settings: the whole callback, its condition and its
    expression with its follow-up tool, runs as one job under their ``task_timeout``. A job whose run
    paused has no end yet: its callback is not run here but once the run ends
    (:mod:`tai42_kit.backend.follow_up`). Over a failed call's result none is run.
    """
    if isinstance(result, ParkSignal):
        return None
    async with dispatched_job(budget=settings.task_timeout):
        return await run_callback(result, callback)
