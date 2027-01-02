"""Every record that names a tool carries the one retry choice, and a target that runs no tool refuses another one."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from tai42_contract.backend.callback import CallbackSchema
from tai42_contract.backend.scheduling import ScheduleCreate
from tai42_contract.conversations import ApiConversationRouteCreate
from tai42_contract.hooks import HookRegister
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import AgentTemplateBody

_HOOK: dict[str, Any] = {"name": "on-event", "topic": "events", "target_kind": "tool", "target_name": "relay"}
_SCHEDULE: dict[str, Any] = {"target_kind": "tool", "target_name": "relay"}
_ROUTE: dict[str, Any] = {
    "route_name": "chat-line",
    "door": "api:conversations-messages",
    "target_kind": "tool",
    "target_name": "relay",
}

_RECORDS: list[tuple[type[BaseModel], dict[str, Any]]] = [
    (HookRegister, _HOOK),
    (ScheduleCreate, _SCHEDULE),
    (ApiConversationRouteCreate, _ROUTE),
    (CallbackSchema, {"tool": "relay"}),
    (AgentTemplateBody, {"kind": "assistant", "instructions": "Help."}),
]


@pytest.mark.parametrize(("record", "body"), _RECORDS, ids=lambda value: getattr(value, "__name__", ""))
def test_a_record_keeps_its_choice_and_one_without_it_reads_the_default(
    record: type[BaseModel], body: dict[str, Any]
) -> None:
    adapter: TypeAdapter[Any] = TypeAdapter(record)
    assert adapter.validate_python(body).retry is RetryLevel.NEVER_REACHED
    chosen = adapter.validate_python({**body, "retry": "not_known"})
    assert adapter.validate_json(chosen.model_dump_json()).retry is RetryLevel.NOT_KNOWN


@pytest.mark.parametrize("kind", ["agent", "session"])
@pytest.mark.parametrize(
    ("record", "body"),
    [
        (HookRegister, _HOOK),
        (ScheduleCreate, {**_SCHEDULE, "input": {"text": "hello"}}),
        (ApiConversationRouteCreate, _ROUTE),
    ],
    ids=["hook", "schedule", "route"],
)
def test_a_target_that_runs_no_tool_refuses_a_choice_other_than_the_default(
    record: type[BaseModel], body: dict[str, Any], kind: str
) -> None:
    aimed = {**body, "target_kind": kind, "target_name": "t-1"}
    record.model_validate({**aimed, "retry": "never_reached"})
    with pytest.raises(ValidationError, match="retry can only shape a tool target's"):
        record.model_validate({**aimed, "retry": "never"})
