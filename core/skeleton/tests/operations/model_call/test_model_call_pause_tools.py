"""The model call's tool faces and hidden tools: their run kind and pause declarations, the chain delivery's statuses,
and the notice that tells a superseded holder of the call, sent under the door's declaration the pause kept."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.interactions import (
    CallerAskLanding,
    ChainedResume,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
    current_caller_ask_landing,
    declare_holder_caller_ask_landing,
)
from tai42_contract.tools import TOOL_META_HIDDEN, TOOL_META_PAUSES, TOOL_META_RUN_KIND

from tai42_skeleton.operations import operation_metadata_of
from tai42_skeleton.operations.model_call.names import (
    MODEL_CALL_CHAIN_DELIVERY_TOOL,
    MODEL_CALL_RESUME_TOOL,
    MODEL_CALL_RUN_KIND,
)
from tai42_skeleton.operations.model_call.operation import model_call
from tai42_skeleton.operations.model_call.pause import chain, resume_tool
from tai42_skeleton.operations.model_call.pause.chain import register_model_call_chain_tool
from tai42_skeleton.operations.model_call.pause.resume import tell_superseded_holder
from tai42_skeleton.operations.model_call.pause.resume_tool import RESUME_TOOL_META, register_model_call_resume_tool
from tai42_skeleton.operations.projection import _face_meta

from ._rig import Rig, rig_bound

_DESCRIPTION = (
    "Call a model with a prompt, optional tools, an optional answer schema and an optional thread it remembers; "
    "returns the answer."
)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


def test_the_tool_face_declares_the_model_call_run_kind_and_that_it_pauses() -> None:
    metadata = operation_metadata_of(model_call)
    assert _face_meta(metadata) == {TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND, TOOL_META_PAUSES: True}
    assert metadata.face_name == "model_call"
    assert model_call.__doc__ == _DESCRIPTION


def test_the_hidden_tools_are_registered_with_the_run_kind_and_hidden(rig: Rig) -> None:
    register_model_call_resume_tool()
    register_model_call_chain_tool()
    assert set(rig.tools.registered) == {MODEL_CALL_RESUME_TOOL, MODEL_CALL_CHAIN_DELIVERY_TOOL}
    assert RESUME_TOOL_META == {TOOL_META_HIDDEN: True, TOOL_META_PAUSES: True, TOOL_META_RUN_KIND: MODEL_CALL_RUN_KIND}


async def test_the_resume_tool_takes_what_the_platform_hands_a_continuation(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    resumed: list[tuple[str, Any]] = []

    async def _resume(interaction_id: str, answer: Any) -> Any:
        resumed.append((interaction_id, answer))
        return "the call's end"

    monkeypatch.setattr(resume_tool, "resume_model_call", _resume)
    register_model_call_resume_tool()
    ask_result = {"answer": "blue", "reply_to": None, "params": None}

    handed = {"interaction_id": "q1", "ask_result": ask_result, "answered_by": "alice"}
    assert await rig.tools.registered[MODEL_CALL_RESUME_TOOL](**handed) == "the call's end"

    assert resumed == [("q1", ask_result)]


@pytest.mark.parametrize(
    ("status", "result", "handed"),
    [
        ("succeeded", {"value": 1}, {"value": 1}),
        ("failed", {"status": "failed", "error": "the nested run broke"}, None),
    ],
)
async def test_a_nested_runs_end_is_handed_to_the_call_it_was_nested_in(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, status: str, result: Any, handed: Any
) -> None:
    resumed: list[tuple[str, Any]] = []

    async def _resume(interaction_id: str, answer: Any) -> Any:
        resumed.append((interaction_id, answer))
        return "the call's end"

    monkeypatch.setattr(chain, "resume_model_call", _resume)
    assert await chain.model_call_deliver_chained("chain-1", status, result) == "the call's end"
    [(key, answer)] = resumed
    assert key == "chain-1"
    if handed is not None:
        assert answer == handed
    else:
        assert answer == chain.park_error_answer(chain.failed_outcome_text(result))


async def test_the_chain_delivery_tool_raises_a_failed_end_as_the_terminal_failure(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    ends: list[Any] = [RunFailed(outcome={"why": "no such record"}, reply="Sorry, that did not work.")]

    async def _resume(_interaction_id: str, _answer: Any) -> Any:
        return ends.pop()

    monkeypatch.setattr(chain, "resume_model_call", _resume)
    with pytest.raises(RunTerminalFailed) as raised:
        await chain.model_call_deliver_chained("chain-1", "succeeded", "done")
    assert (raised.value.outcome, raised.value.reply) == ({"why": "no such record"}, "Sorry, that did not work.")

    for end in (SuspendedInteraction(interaction_id="q1"), {"outcome": "a value of the run's own"}, None):
        ends.append(end)
        assert await chain.model_call_deliver_chained("chain-1", "succeeded", "done") is end


async def test_an_unknown_chain_status_raises(rig: Rig) -> None:
    with pytest.raises(ValueError, match="unknown chain status 'lost'"):
        await chain.model_call_deliver_chained("chain-1", "lost")


@pytest.mark.parametrize("resumers", [None, CallerAskLanding(can_land=False, label="resumer")])
async def test_a_superseded_holder_is_told_under_the_landing_the_pause_kept(
    rig: Rig, resumers: CallerAskLanding | None
) -> None:
    told: list[tuple[str, dict[str, Any], Any, CallerAskLanding | None]] = []

    async def _run_tool(tool: str, payload: dict[str, Any], *, continues_chain: Any = None) -> None:
        told.append((tool, payload, continues_chain, current_caller_ask_landing()))

    rig.tools.run_tool = _run_tool  # type: ignore[attr-defined]
    landing = CallerAskLanding(can_land=True, label="route-a")
    routing = ChainedResume(delivery_tool="holder_delivery", chain_key="chain-1", asked_by=("outer",))

    with declare_holder_caller_ask_landing(resumers):
        await tell_superseded_holder(routing, {"caller_ask_landing": landing.model_dump(mode="json")})
        assert current_caller_ask_landing() == resumers

    [(tool, payload, continues_chain, declared)] = told
    assert tool == "holder_delivery"
    assert payload["chain_token"] == "chain-1"
    assert continues_chain == ("outer",)
    assert declared == landing
    assert current_caller_ask_landing() is None
