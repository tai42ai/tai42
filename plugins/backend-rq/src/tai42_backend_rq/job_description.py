"""The description of a dispatched tool's job: the text of its call that RQ logs and keeps on the job's record."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from rq.utils import get_call_string
from tai42_kit.backend import recorded_job_kwargs

from tai42_backend_rq.settings import rq_settings
from tai42_backend_rq.tasks import tool_execution


async def tool_job_description(args: Sequence[Any], kwargs: dict[str, Any]) -> str:
    """The call of ``tool_execution`` as RQ writes one, its arguments as a record of the job shows them."""
    recorded = await recorded_job_kwargs(kwargs, rq_settings().tool_name_arg)
    # RQ answers None for a call of no function name alone.
    return cast("str", get_call_string(f"{tool_execution.__module__}.{tool_execution.__qualname__}", args, recorded))
