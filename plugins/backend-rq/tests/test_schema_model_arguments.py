"""A tool argument whose type is a model built at run time from a JSON schema reaches the worker's tool.

Such a model names no importable class. The async branch queues it as its JSON form; RQ stores
the job through its own serializer, and the worker runs the named tool with the job's kwargs,
which the tool's validation turns back into the model.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import fakeredis
import pytest
from pydantic import TypeAdapter
from rq.job import Job
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data import json_schema_to_pydantic_model

from tai42_backend_rq import task_door, tasks

from .conftest import make_client_ctx

_INPUT = json_schema_to_pydantic_model(
    {
        "type": "object",
        "properties": {
            "target": {
                "type": "object",
                "title": "Target",
                "properties": {"label": {"type": "string"}, "item-count": {"type": "integer"}},
                "required": ["label"],
            }
        },
        "required": ["target"],
    },
    "InputModel",
)
Target = _INPUT.model_fields["target"].annotation


async def schema_tool(target: Target) -> str:  # type: ignore[valid-type]
    """Name the target."""
    return target.label


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[fakeredis.FakeStrictRedis]:
    """An in-memory Redis the door enqueues into, under the default settings queue."""
    monkeypatch.delenv("RQ_QUEUE_NAME", raising=False)
    reset_all_settings()
    conn = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(task_door, "client_ctx", make_client_ctx(conn))
    try:
        yield conn
    finally:
        reset_all_settings()


async def test_the_worker_runs_the_tool_with_the_schema_built_models_data(app: Any, redis: Any) -> None:
    branch = app.extensions.factories["async_task"](schema_tool, "schema_tool", "doc")
    reply = await branch(target=Target(label="a", **{"item-count": 3}))

    stored = Job.fetch(reply["task_id"], connection=redis)
    app.tools.run_result = "ran"
    assert await tasks.tool_execution(*stored.args, **stored.kwargs) == "ran"

    [(tool_name, arguments)] = app.tools.run_calls
    assert (tool_name, arguments) == ("schema_tool", {"target": {"label": "a", "item-count": 3}})
    assert TypeAdapter(Target).validate_python(arguments["target"]) == Target(label="a", **{"item-count": 3})
