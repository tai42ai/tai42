"""The write of a route over a model call that can ask its caller: refused, and nothing stored, unless the route carries
both the program that says the question and the program that takes its answer."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.conversations import ConversationRouteCreate
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.conversations import target_validators
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import ValidationRejectedError
from tai42_skeleton.presets import baked

from .conftest import MODEL_CALL_BASE

_REPLY: dict[str, Any] = {"reply_expr": TemplatedText(content=".result")}
_RESUME: dict[str, Any] = {"resume_expr": TemplatedText(content="$parked[0].id")}


@pytest.fixture
def asking_call(wired: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The wired stores, ``call-preset`` a saved model call whose baked ``tools`` name ``ask``.

    ``outer-preset`` is saved over the branch ``call-preset_exta`` and bakes nothing.
    """
    bodies = {
        "call-preset": PresetBody(base_tool=MODEL_CALL_BASE, description="d", fixed_kwargs={"tools": ["ask"]}),
        "outer-preset": PresetBody(base_tool="call-preset_exta", description="d"),
    }

    async def _body(name: str) -> PresetBody:
        if name not in bodies:
            raise PresetNotFoundError(name)
        return bodies[name]

    for reader in (target_validators, baked):
        monkeypatch.setattr(reader, "component_store_configured", lambda _component: True)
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


def _line(missing: str, preset: str = "call-preset") -> str:
    return (
        f"preset {preset!r} runs model call {MODEL_CALL_BASE!r}, which can ask its caller (its tools include "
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


@pytest.mark.parametrize(
    ("target_name", "preset"),
    [("call-preset_exta", "call-preset"), ("outer-preset", "outer-preset")],
    ids=["a branch of the preset", "a preset over that branch"],
)
async def test_a_route_that_reaches_the_asking_call_through_a_branch_is_refused_as_the_preset_is(
    asking_call: Any, target_name: str, preset: str
) -> None:
    with pytest.raises(ValidationRejectedError) as refused:
        await _write(target_name)
    assert str(refused.value) == _line("no reply_expr and no resume_expr", preset)
    assert asking_call.rows == {}

    assert (await _write(target_name, **_REPLY, **_RESUME))["created"] is True


async def test_the_owner_of_the_base_tool_judges_a_branch_by_its_presets_body(asking_call: Any) -> None:
    judged: list[PresetBody | None] = []

    async def _owner(_route: ConversationRouteCreate, candidate: PresetBody | None) -> list[str]:
        judged.append(candidate)
        return ["the owner refuses it"]

    instance.app.conversations.register_target_validator("tool", MODEL_CALL_BASE, _owner)
    with pytest.raises(ValidationRejectedError, match="the owner refuses it"):
        await _write("call-preset_exta", **_REPLY, **_RESUME)
    assert judged == [await instance.app.presets.store.get_active_body("call-preset")]
