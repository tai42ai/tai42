"""The callback of a task whose run pauses: run once, as a job of its own, over the run's good end.

The callback a backend chains to a job reads that job's own result. A run that pauses to ask ends in
no job of its own, so its job also declares what follows the run (:func:`task_follow_up`): the hidden
``backend_follow_up`` tool, which the platform runs over the run's good end. The tool
(:func:`register_follow_up`) queues one job that runs the callback over that end
(:func:`run_followed_end`). The platform may hand the same end over again; the first job to start it
runs it, and any other ends without running it.
"""

# Annotations stay evaluated: the registered tool names the backend's module, not this one.

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic_core import to_jsonable_python
from tai42_contract.app import tai42_app
from tai42_contract.backend.dispatch import TaskDoor
from tai42_contract.interactions import RunFollowUp

from tai42_kit.backend.callback_run import CallbackSchema, run_callback
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.tool_surface import FOLLOW_UP_TOOL, backend_tool
from tai42_kit.utils.schedule_subject import FOLLOWED_END_ARG


class FollowedEnd(BaseModel):
    """The good end of a run that paused, and the ``callback`` to run over it.

    ``completion_id`` names the end: the same however often the platform hands it over.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    callback: CallbackSchema
    result: Any
    completion_id: str


def task_follow_up(callback: CallbackSchema, queue: str | None) -> RunFollowUp:
    """What follows the run of a task with ``callback`` where it pauses; ``queue`` is the label the task was sent to."""
    return RunFollowUp(tool=FOLLOW_UP_TOOL, context={"callback": callback.model_dump(mode="json"), "queue": queue})


def register_follow_up(door: TaskDoor[Any], settings: Callable[[], BackendDispatchSettings], module: str) -> None:
    """Register the hidden ``backend_follow_up`` tool over ``door``, as a tool of the backend package ``module``."""

    @backend_tool(module, hidden=True)
    async def backend_follow_up(callback: CallbackSchema, queue: str | None, result: Any, completion_id: str) -> None:
        """Queue the callback of a paused task over its run's end; run by the platform's own delivery alone."""
        tai42_app.interactions.assert_delivery_authorized(completion_id)
        end = FollowedEnd(callback=callback, result=to_jsonable_python(result), completion_id=completion_id)
        kwargs = {settings().tool_name_arg: FOLLOW_UP_TOOL, FOLLOWED_END_ARG: end.model_dump(mode="json")}
        # The callback runs where the task ran: on the queue of the label it was sent to.
        await door.submit((), kwargs, {} if queue is None else {"queue": queue}, None)


def pop_followed_end(kwargs: dict[str, Any]) -> FollowedEnd | None:
    """Strip the reserved end from a job's ``kwargs``: ``None`` for a job that runs a tool.

    Mutates ``kwargs`` in place. A malformed value raises loudly.
    """
    raw = kwargs.pop(FOLLOWED_END_ARG, None)
    return None if raw is None else FollowedEnd.model_validate(raw)


async def run_followed_end(end: FollowedEnd) -> Any:
    """Run ``end``'s callback over its result, or nothing where another job already started it or the call failed."""
    if not await tai42_app.interactions.claim_follow_up(end.completion_id):
        return None
    return await run_callback(end.result, end.callback)
