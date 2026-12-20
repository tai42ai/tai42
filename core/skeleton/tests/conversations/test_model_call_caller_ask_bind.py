"""The write of a route over a model call that can ask its caller: refused, and nothing stored, unless the route carries
both the program that says the question and the program that takes its answer."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.conversations import target_validators
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import ValidationRejectedError

from .conftest import MODEL_CALL_BASE

_REPLY: dict[str, Any] = {"reply_expr": TemplatedText(content=".result")}
_RESUME: dict[str, Any] = {"resume_expr": TemplatedText(content="$parked[0].id")}


@pytest.fixture
def asking_call(wired: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The wired stores, ``call-preset`` a saved model call whose baked ``tools`` name ``ask``."""

    async def _body(name: str) -> PresetBody:
        if name != "call-preset":
            raise PresetNotFoundError(name)
        return PresetBody(base_tool=MODEL_CALL_BASE, description="d", fixed_kwargs={"tools": ["ask"]})

    monkeypatch.setattr(target_validators, "component_store_configured", lambda _component: True)
    monkeypatch.setattr(instance.app.presets.store, "get_active_body", _body)
    return wired


async def _write(target_name: str = "call-preset", **programs: Any) -> dict[str, Any]:
    return await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name=target_name,
        runs_as="svc",
        callback_url="https://example.com/cb",
        **programs,
    )


def _line(missing: str) -> str:
    return (
        f"preset 'call-preset' runs model call {MODEL_CALL_BASE!r}, which can ask its caller (its tools include "
        f"'ask') but the route declares {missing}: a caller-ask has no reply/resume path"
    )


@pytest.mark.parametrize(
    ("programs", "missing"),
    [
        ({}, "no reply_expr and no resume_expr"),
        (_REPLY, "no resume_expr"),
        (_RESUME, "no reply_expr"),
    ],
    ids=["neither program", "the reply's alone", "the resume's alone"],
)
async def test_a_route_lacking_a_program_is_refused_at_create_and_at_update(
    asking_call: Any, programs: dict[str, Any], missing: str
) -> None:
    with pytest.raises(ValidationRejectedError) as refused:
        await _write(**programs)
    assert str(refused.value) == _line(missing)
    assert asking_call.rows == {}

    assert (await _write(**_REPLY, **_RESUME))["created"] is True
    stored = asking_call.rows["chat"]

    with pytest.raises(ValidationRejectedError) as refused:
        await _write(**programs)
    assert str(refused.value) == _line(missing)
    assert asking_call.rows == {"chat": stored}


async def test_a_route_over_the_model_call_itself_is_never_refused_at_a_write(asking_call: Any) -> None:
    assert (await _write(MODEL_CALL_BASE))["created"] is True
    assert (await _write(MODEL_CALL_BASE, **_REPLY))["created"] is False
