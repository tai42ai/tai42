"""The turns of a channel's route over a model call that asks its caller: the question said to the address and answered
by it where the route carries both programs, and a call that names ``ask`` ended at its start where it lacks one. The
end of a run that asked another person reaches the address after that person's answer.

The model call, the builtin ``ask`` and the resume run as they do live, every store in process.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.conversations import ChannelConversationRoute
from tai42_contract.doors import DoorDeclaration
from tai42_contract.interactions import CallerAskNoLanding
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations import target_validators
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import model_call as turn_model_call
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.operations.model_call.pause.index import pause_index

from .._fakes.scripted_chat import answer
from .._fakes.worker_task_door import serve_task_branches
from .._held_door import held_door
from ..operations.model_call._asking_platform import (
    ALICE,
    AskingPlatform,
    ask_call,
    asking_platform,
    bound_as_alice,
    step,
    tool_call,
)
from ..operations.model_call._rig import DURABLE
from .conftest import FakeChannel, FakeManager, _settle, _store, _wire, serve_tool

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")

_OUR, _ADDRESS = "+15550001111", "+15550002222"

#: The channel's door, as a channel declares it: a model call may start on it.
_CHANNEL_DOOR = DoorDeclaration(
    name="channel:twilio", identity="record", thread="session", may_start=("tool-run", "model-call"), owner=__name__
)


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


def _serve_route(
    monkeypatch: pytest.MonkeyPatch, platform: AskingPlatform, target_name: str, **programs: str
) -> FakeChannel:
    """Serve one channel route over ``target_name`` carrying ``programs``; the channel it answers on."""
    rendered: dict[str, Any] = {name: TemplatedText(content=program) for name, program in programs.items()}
    route = ChannelConversationRoute(
        owner="alice",
        route_name="line",
        door="channel:twilio",
        target_kind="tool",
        target_name=target_name,
        runs_as="alice",
        our_identity=_OUR,
        runs_as_fingerprint="fp-1",
        **rendered,
    )
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route), channel)
    serve_tool(monkeypatch, platform.app.tools)
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", bound_as_alice)
    return channel


async def _turn(text: str, provider_message_id: str) -> ConversationRecord:
    """One message of the address, and its turn run to its end."""
    with held_door(_CHANNEL_DOOR):
        message_id = await intake_module.accept(
            "twilio",
            _OUR,
            _ADDRESS,
            _ADDRESS,
            text,
            provider_message_id,
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
        await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    return record


async def test_a_question_reaches_the_address_and_its_next_message_answers_it(
    conversations_env: Any, platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations_env.seed_route("line")
    await platform.saved_call("assistant", tools=["ask"], checkpoint_provider=DURABLE)
    _serve_route(
        monkeypatch,
        platform,
        "assistant",
        reply_expr="if ($asks | length) > 0 then $asks[0].question else . end",
        resume_expr="if ($parked | length) > 0 then {id: $parked[0].id, payload: .message} else null end",
        start_expr="if ($parked | length) > 0 then null else {input: {text: .message}} end",
    )
    platform.stores.script(step(ask_call(to="caller", question="which colour?")))
    asked = await _turn("paint it", "P1")
    assert asked.answer == "which colour?"
    [question] = await platform.standing()
    resumed = platform.stores.script(answer("painted blue"))

    answered = await _turn("blue", "P2")

    assert answered.answer == "painted blue"
    [line] = [message for message in resumed.sent[0] if isinstance(message, ToolMessage)]
    assert '"answer": "blue"' in str(line.content)
    assert await platform.questions() == [question]
    assert await platform.standing() == []


async def test_a_message_that_answers_a_held_calls_question_is_replied_to_with_the_targets_own_end(
    conversations_env: Any, platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations_env.seed_route("line")
    await platform.saved_call("held", tools=["ask"], thread="held", checkpoint_provider=DURABLE)
    fixed = {"tools": ["held"], "checkpoint_provider": DURABLE}
    await platform.app.preset_manager.register(
        "assistant", "model_call", fixed, [], "Ends with a status.", output_map='{status: "success", said: .}'
    )
    channel = _serve_route(
        monkeypatch,
        platform,
        "assistant",
        reply_expr='if ($asks | length) > 0 then $asks[0].question else "DONE:" + .status end',
        resume_expr="if ($parked | length) > 0 then {id: $parked[0].id, payload: .message} else null end",
        start_expr="if ($parked | length) > 0 then null else {input: {text: .message}} end",
    )
    platform.stores.script(step(tool_call("held", input={"text": "ask"})))
    platform.stores.script(step(ask_call(to="caller", question="which colour?")))
    assert (await _turn("paint it", "P1")).answer == "which colour?"
    assert len(await platform.standing()) == 1
    platform.stores.script(answer("the held call's text"))
    platform.stores.script(answer("painted blue"))

    answered = await _turn("blue", "P2")
    await platform.redeliver_due()
    await _settle()

    assert (answered.error, answered.answer) == (None, "DONE:success")
    assert len(channel.sends) == 2


async def test_a_turn_reads_once_whether_its_target_runs_a_model_call(
    conversations_env: Any, platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations_env.seed_route("line")
    await platform.saved_call("assistant", tools=["ask"], checkpoint_provider=DURABLE)
    _serve_route(
        monkeypatch,
        platform,
        "assistant",
        reply_expr="if ($asks | length) > 0 then $asks[0].question else . end",
        resume_expr="if ($parked | length) > 0 then {id: $parked[0].id, payload: .message} else null end",
    )
    read, targets = target_validators.runs_model_call, []

    async def _read(target_name: str) -> bool:
        targets.append(target_name)
        return await read(target_name)

    monkeypatch.setattr(target_validators, "runs_model_call", _read)
    monkeypatch.setattr(turn_model_call, "runs_model_call", _read)
    platform.stores.script(step(ask_call(to="caller", question="which colour?")))

    asked = await _turn("paint it", "P1")

    assert asked.answer == "which colour?"
    assert targets == ["assistant"]


@pytest.mark.parametrize(
    "program", [{}, {"reply_expr": ".result"}, {"resume_expr": "null"}], ids=["neither", "the reply's", "the resume's"]
)
async def test_a_turn_that_names_ask_where_no_answer_comes_back_ends_at_its_start(
    conversations_env: Any, platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, program: dict[str, str]
) -> None:
    conversations_env.seed_route("line")
    tools = 'if .message == "ask a person" then ["as*"] else ["ask"] end'
    call_input = f'{{input: {{text: .message}}, checkpoint_provider: "{DURABLE}", tools: ({tools})}}'
    _serve_route(monkeypatch, platform, "model_call", start_expr=call_input, **program)
    platform.stores.script(step(ask_call()))
    await _turn("ask a person", "P1")
    [question] = await platform.standing()
    entry = await pause_index().read_entry(question)
    assert entry is not None
    refused = platform.stores.script()

    record = await _turn("ask me", "P2")

    assert str(CallerAskNoLanding("line")) in str(record.error)
    assert refused.sent == []
    assert await platform.questions() == [question]
    assert await platform.standing() == [question]
    assert await pause_index().live_steps(entry["thread_key"]) == [entry["superstep_id"]]


async def test_the_end_of_a_waited_background_run_reaches_the_address_after_another_persons_answer(
    conversations_env: Any, platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations_env.seed_route("line")
    serve_task_branches(monkeypatch, ALICE)
    fixed = {"tools": ["ask"], "checkpoint_provider": DURABLE, "thread": "line"}
    await platform.app.preset_manager.register("assistant", "model_call", fixed, [["sync_task"]], "The saved call.")
    channel = _serve_route(
        monkeypatch, platform, "assistant_sync_task", start_expr="{input: {text: .message}}", reply_expr="."
    )
    platform.stores.script(step(ask_call(question="which colour?")))
    await _turn("paint it", "P1")
    [question] = await platform.standing()
    said = len(channel.sends)
    platform.stores.script(answer("painted blue"))

    await platform.answer(question, "blue")
    await _settle()

    assert [sent.message for sent in channel.sends[said:]] == ["painted blue"]
