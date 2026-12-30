"""What a record of a queued job shows of its arguments: a backend's text of the job, or its answer that lists it."""

from __future__ import annotations

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.secrets import SECRET_PLACEHOLDER, mask_secrets

from tai42_kit.utils.data.recorded_arguments import recorded_tool_arguments
from tai42_kit.utils.schedule_subject import WAITING_RUN_ARG, is_reserved_schedule_key


async def recorded_job_kwargs(kwargs: dict[str, Any], tool_name_arg: str) -> dict[str, Any]:
    """A job's ``kwargs`` as a record of the job shows them: the placeholder for each argument its tool marks a secret.

    ``kwargs[tool_name_arg]`` names the tool; its name and what the platform stamps on the job are no arguments
    of the tool and read as given, but for the run that waits for the job: it holds that run's input, whose secrets
    no schema marks here, and is the placeholder whole. The record is kept and shown when the job runs, by when the
    app may hold a tool it does not hold now, so where the job names no tool the app holds every argument is the
    placeholder. ``kwargs`` is never mutated: the job runs on it.
    """
    tools, name = tai42_app.tools, kwargs.get(tool_name_arg)
    arguments = {
        key: value for key, value in kwargs.items() if key != tool_name_arg and not is_reserved_schedule_key(key)
    }
    waiting = {WAITING_RUN_ARG: SECRET_PLACEHOLDER} if WAITING_RUN_ARG in kwargs else {}
    if name is None or not await tools.has_tool(name):
        return {**kwargs, **waiting, **dict.fromkeys(arguments, SECRET_PLACEHOLDER)}
    return {**kwargs, **waiting, **mask_secrets(recorded_tool_arguments(arguments, await tools.get_tool(name)))}


__all__ = ["recorded_job_kwargs"]
