"""A tool argument whose type is a model built at run time from a JSON schema reaches the worker's tool.

Such a model names no importable class. The async branch queues it as its JSON form; RQ stores
the job through its own serializer, and the worker runs the named tool with the job's kwargs,
which the tool's validation turns back into the model.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import TypeAdapter
from tai42_kit.utils.data import json_schema_to_pydantic_model

from tai42_backend_rq.job_loop import PrivateLoopJob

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


async def schema_tool(target: Any) -> str:
    """Name the target."""
    return target.label


schema_tool.__annotations__["target"] = Target


def test_the_worker_runs_the_tool_with_the_schema_built_models_data(app: Any, redis: Any) -> None:
    _kind, factory = app.extensions.registered["async_task"]
    # The submit runs on a loop of its own; the job then runs on its job class's, as on a worker.
    reply = asyncio.run(factory(schema_tool, "schema_tool", "doc")(target=Target(label="a", **{"item-count": 3})))

    stored = PrivateLoopJob.fetch(reply["task_id"], connection=redis)
    app.tools.run_result = "ran"
    assert stored.perform() == "ran"

    [(tool_name, arguments)] = app.tools.run_calls
    assert (tool_name, arguments) == ("schema_tool", {"target": {"label": "a", "item-count": 3}})
    assert TypeAdapter(Target).validate_python(arguments["target"]) == Target(label="a", **{"item-count": 3})
