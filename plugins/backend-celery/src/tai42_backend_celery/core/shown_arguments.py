"""What Celery shows of a ``tool_execution`` job's arguments: the text its message carries for logs and events.

A worker logs that text, and its events carry it, in place of the keyword arguments themselves. A job's
positional arguments are none of its tool's, so Celery's own text of them stands.
"""

from __future__ import annotations

from typing import Any

from celery.utils.saferepr import saferepr
from tai42_kit.backend import recorded_job_kwargs

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.settings import celery_settings


async def shown_arguments(kwargs: dict[str, Any]) -> dict[str, str]:
    """The send option that has Celery show ``kwargs`` as a record of the job does, in Celery's own rendering."""
    recorded = await recorded_job_kwargs(kwargs, celery_settings().tool_name_arg)
    return {"kwargsrepr": saferepr(recorded, celery_app.amqp.kwargsrepr_maxsize)}
