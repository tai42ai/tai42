"""A tool argument whose type is a model built at run time from a JSON schema reaches the worker's tool.

Such a model names no importable class. The async branch queues it as its JSON form; the job's
kwargs cross the app's own task serializer, and the worker runs the named tool with that data,
which the tool's validation turns back into the model.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from celery.backends.cache import CacheBackend
from kombu.serialization import dumps, loads
from pydantic import TypeAdapter
from tai42_kit.utils.data import json_schema_to_pydantic_model

from tai42_backend_celery.core import task_door
from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.tasks import tool_execution

from .conftest import ReleaseRecorder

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


class _SentTask:
    """Stands in for ``tool_execution`` at the door: records the kwargs each send carries."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def apply_async(self, args: Any = None, kwargs: Any = None, **opts: Any) -> Any:
        self.sent.append(kwargs)
        return SimpleNamespace(id="task-1", backend=ReleaseRecorder())


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    task = _SentTask()
    monkeypatch.setattr(task_door, "tool_execution", task)
    return task.sent


def _over_the_wire(kwargs: dict[str, Any]) -> dict[str, Any]:
    """``kwargs`` encoded and decoded by the app's task serializer, as the worker receives them."""
    content_type, encoding, body = dumps(kwargs, serializer=celery_app.conf.task_serializer)
    decoded = loads(body, content_type, encoding)
    assert isinstance(decoded, dict)
    return decoded


def test_the_worker_runs_the_tool_with_the_schema_built_models_data(
    stub_app: Any, sent: list[dict[str, Any]], result_backend: CacheBackend
) -> None:
    _kind, factory = stub_app.extensions.registered["async_task"]
    # The submit runs on a loop of its own; the job then runs on the task's, as on a worker.
    asyncio.run(factory(schema_tool, "schema_tool", "doc")(target=Target(label="a", **{"item-count": 3})))

    [kwargs] = sent
    stub_app.tools.run_result = "ran"
    try:
        out = tool_execution.apply(kwargs=_over_the_wire(kwargs)).get()
    finally:
        tool_execution.close_loop()

    assert out == "ran"
    [(tool_name, arguments)] = stub_app.tools.run_calls
    assert (tool_name, arguments) == ("schema_tool", {"target": {"label": "a", "item-count": 3}})
    assert TypeAdapter(Target).validate_python(arguments["target"]) == Target(label="a", **{"item-count": 3})
