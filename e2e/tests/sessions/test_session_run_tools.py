"""A run's face of a session: ``session_input`` writes an input under the calling run's door, ``session_wait`` reads the
turn it started — its end, or its oldest pending ask the answer door takes, never an ``external`` one —, and
``interaction_answer`` answers through the one answer door, its refusals the door's words. The runs here are started
at ``api:tools`` by the session's owner, an administrator, a restricted key of the owner, or by a person's schedule
firing under their key; the session's own engine calls the tools through its bridge. The read's message and usage are
the turn's own: a work of that turn speaking before the turn's end is never in its answer.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, lose_the_holder
from tai42_e2e.keys import mint_owned, provision_operator
from tai42_e2e.manifests.feature_env import PUBLIC_BASE_URL
from tai42_e2e.manifests.sessions import SESSIONS_INPUT_WAIT_MAX_SECONDS
from tai42_e2e.pending_asks import left_the_inbox
from tai42_e2e.session_log import event, events_named, turn_reply
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import account, close, opened, person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import await_result, await_terminal, run_refused, run_result, submit
from tai42_e2e_kinds.engine import WORK_WORDS
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, SIGNIN_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: A whole-second schedule interval: a scheduler re-arms on integer seconds.
_SCHEDULE_INTERVAL_SECONDS = 2


async def _session(api: Any, uniq: Callable[[str], str], **fields: Any) -> str:
    return await opened(api, await template(api, uniq, **fields))


async def _sent(api: Any, session_id: str, text: str) -> dict[str, Any]:
    return await run_result(api, "session_input", {"session_id": session_id, "text": text})


async def _run_detached(api: Any, tool_name: str, **arguments: Any) -> Any:
    """A member's run of ``tool_name`` through a detached run, to its result: the one-shot run is administrators'."""
    return await await_result(api, await submit(api, tool_name, arguments))


def _bound_refusal(input_id: str) -> tuple[int, str]:
    """The read's refusal past the stack's bound, its input running."""
    return 504, f"the turn did not end within {SESSIONS_INPUT_WAIT_MAX_SECONDS} seconds; input {input_id} is running"


def _asking(question: str, **ask: Any) -> dict[str, Any]:
    return {"kind_settings": {"ask": {"question": question, **ask}}}


async def test_an_input_from_a_run_at_api_tools_records_that_door_and_the_read_answers_its_end(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq)
    accepted = await _sent(api, session_id, "hi")
    assert set(accepted) == {"input_id", "turn"}
    (received,) = await events_named(api, session_id, "input.received")
    assert (received["data"]["input_id"], received["data"]["door"]) == (accepted["input_id"], "api:tools")

    ended = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert ended["turn"] == 1
    assert ended["stopped"] is False
    assert "cause" not in ended
    assert ended["message"] == "echo: hi"
    assert set(ended["usage"]) == {"input_tokens", "output_tokens", "cost_usd"}
    await close(api, session_id)


async def test_the_read_answers_the_turn_s_own_final_and_usage_never_its_work_s(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq, kind_settings={"worded_work": "before"})
    accepted = await _sent(api, session_id, "hi")

    ended = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert (ended["message"], ended["usage"]) == (
        "echo: hi",
        {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0},
    )
    worked = [frame for frame in await events_named(api, session_id, "message.final") if "work_id" in frame]
    assert [(frame["turn"], frame["data"]["text"]) for frame in worked] == [(1, WORK_WORDS)]
    await close(api, session_id)


async def test_the_read_of_an_input_a_forced_close_dropped_answers_its_drop_at_once(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq, kind_settings={"hold": True})
    await _sent(api, session_id, "running")
    await event(api, session_id, "turn.started")
    queued = await _sent(api, session_id, "behind it")
    assert queued["turn"] is None
    await close(api, session_id)
    dropped = await event(api, session_id, "input.dropped")
    assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (queued["input_id"], "closed")

    began = time.monotonic()
    refused = await run_refused(api, "session_wait", session_id=session_id, input_id=queued["input_id"])
    assert refused == (409, f"input {queued['input_id']} was dropped: closed")
    assert time.monotonic() - began < SESSIONS_INPUT_WAIT_MAX_SECONDS


@pytest.mark.needs("kind:accounts")
async def test_a_restricted_key_reads_its_own_input_s_turn_in_its_principal_s_session_and_no_other_binding_s(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    _, owner = await account(sessions_stack, uniq)
    _, raw = await mint_owned(owner, uniq)
    keyed = sessions_stack.api().with_token(raw)
    session_id = await _session(owner, uniq)
    owners = await _run_detached(owner, "session_input", session_id=session_id, text="from the account")
    await _run_detached(owner, "session_wait", session_id=session_id, input_id=owners["input_id"])

    keys = await _run_detached(keyed, "session_input", session_id=session_id, text="from the key")
    ended = await _run_detached(keyed, "session_wait", session_id=session_id, input_id=keys["input_id"])
    assert (ended["turn"], ended["message"]) == (2, "echo: from the key")
    assert set(ended["usage"]) == {"input_tokens", "output_tokens", "cost_usd"}
    refused = await await_terminal(
        keyed, await submit(keyed, "session_wait", {"session_id": session_id, "input_id": owners["input_id"]})
    )
    assert (refused["status"], refused["error"]) == (
        "failed",
        f"input {owners['input_id']} is not yours or does not exist",
    )
    await close(owner, session_id)


# A fire on a backend whose job loop is not the serving loop takes no hold, so the walk starts the turn: fast here.
@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_an_input_from_a_schedule_s_fire_records_the_schedule_door_and_runs_as_a_turn(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(sessions_takeover_stack, uniq)
    api = key.api(sessions_takeover_stack.base_url())
    session_id = await _session(api, uniq)
    schedule_name = uniq("session-input").replace("_", "-")
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": "session_input",
            "tool_kwargs": {"session_id": session_id, "text": "tick"},
            "cadence": {"kind": "interval", "every": _SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": schedule_name,
            "runs_as": key.key_id,
        },
    )
    try:
        received = await event(api, session_id, "input.received")
    finally:
        await api.delete(f"/api/schedules/{schedule_name}")
    assert received["data"]["door"] == "schedule"
    started = await event(api, session_id, "turn.started")
    assert started["data"]["input_id"] == received["data"]["input_id"]
    assert await turn_reply(api, session_id) == "echo: tick"
    await close(api, session_id)


async def test_the_read_hands_the_pending_ask_a_free_answer_through_the_tool_goes_on_and_the_next_read_ends(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq, **_asking("Which release?", answer_format="free"))
    accepted = await _sent(api, session_id, "go")

    waiting = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    ask = waiting["ask"]
    assert waiting["turn"] == 1
    assert (ask["question"], ask["answer_format"]) == ("Which release?", "free")
    asked = await event(api, session_id, "ask")
    assert ask["interaction_id"] == asked["data"]["ask_id"]

    answered = await run_result(
        api, "interaction_answer", {"interaction_id": ask["interaction_id"], "answer": {"approve": True}}
    )
    assert answered == {"interaction_id": ask["interaction_id"], "status": "answered"}
    ended = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert ended["stopped"] is False
    reply = json.loads(ended["message"].removeprefix("echo: "))
    assert reply["answer"]["answer"] == {"approve": True}
    await close(api, session_id)


async def test_the_bound_refuses_the_read_and_a_read_after_it_finds_the_turn_where_it_is(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq, kind_settings={"hold": True, "unanswered_after_hold": True})
    accepted = await _sent(api, session_id, "long")
    assert await run_refused(
        api, "session_wait", session_id=session_id, input_id=accepted["input_id"]
    ) == _bound_refusal(accepted["input_id"])
    await api.post(f"/api/sessions/{session_id}/stop")
    stopped = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert stopped["stopped"] is True
    assert "cause" not in stopped
    assert "message" not in stopped
    await close(api, session_id)


async def test_a_turn_ended_by_its_ask_expired_with_kill_is_read_with_its_cause(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq, **_asking("Still there?", on_expiry="kill", expiry_seconds=2))
    accepted = await _sent(api, session_id, "go")
    await event(api, session_id, "ask.expired")
    ended = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert (ended["stopped"], ended["cause"]) == (True, "ask expired")
    await close(api, session_id)


async def test_an_ask_the_owner_answered_first_is_refused_to_the_run_and_its_next_read_ends(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq, **_asking("Ship it?", answer_format="confirm"))
    accepted = await _sent(api, session_id, "go")
    ask = (await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]}))["ask"]

    await api.post(f"/api/interactions/{ask['interaction_id']}/answer", json={"answer": True})

    assert await run_refused(api, "interaction_answer", interaction_id=ask["interaction_id"], answer=False) == (
        409,
        "Interaction already answered",
    )
    ended = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert ended["stopped"] is False
    await close(api, session_id)


async def test_an_ask_withdrawn_worker_lost_under_the_run_s_answer_is_refused_and_the_next_read_goes_on(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_takeover_stack.api()
    own_question, call_question = uniq("deploy-now"), uniq("which-region")
    # The engine keeps the turn's ask and its call across the loss, so the next holder's turn presents the call again
    # and reads its lost result, then waits on the turn's own ask.
    script = {
        "ask": {"question": own_question, "answer_format": "confirm"},
        "ask_beside": {"tool": "ask", "arguments": {"question": call_question}},
    }
    session_id = await _session(api, uniq, tools=["ask"], kind_settings=script)
    accepted = await _sent(api, session_id, "go")
    await event(api, session_id, "ask", count=2)
    asks = {frame["data"]["question"]: frame["data"] for frame in await events_named(api, session_id, "ask")}
    own_id, ask_id = asks[own_question]["ask_id"], asks[call_question]["ask_id"]
    call_id = asks[call_question]["call_id"]

    lose_the_holder(sessions_takeover_stack)

    withdrawn = await event(api, session_id, "ask.withdrawn", deadline=TAKE_OVER_DEADLINE)
    assert withdrawn["data"] == {"ask_id": ask_id, "cause": "worker lost"}
    await left_the_inbox(api, ask_id)
    assert await run_refused(api, "interaction_answer", interaction_id=ask_id, answer="eu") == (
        409,
        f"ask {ask_id} was withdrawn (worker lost)",
    )
    waiting = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert waiting["ask"]["interaction_id"] == own_id
    await run_result(api, "interaction_answer", {"interaction_id": own_id, "answer": True})
    ended = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert ended["stopped"] is False
    reply = json.loads(ended["message"].removeprefix("echo: "))
    assert reply["call"] == {"ok": False, "result": None, "error": f"call {call_id} was lost with its worker"}
    await close(api, session_id)


async def test_the_answer_from_a_run_of_another_principal_is_refused(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    other = api.with_token(await provision_operator(sessions_stack, api, uniq))
    session_id = await _session(api, uniq, **_asking("Ship it?", answer_format="confirm"))
    await _sent(api, session_id, "go")
    ask_id = str((await event(api, session_id, "ask"))["data"]["ask_id"])
    assert await run_refused(other, "interaction_answer", interaction_id=ask_id, answer=True) == (
        403,
        "interaction is addressed to another identity",
    )
    await close(api, session_id)


async def test_two_asks_side_by_side_are_handed_oldest_first_and_never_again_once_answered(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(
        api,
        uniq,
        tools=["ask"],
        kind_settings={"call_tool": "ask", "call_arguments_each": [{"question": "first?"}, {"question": "second?"}]},
    )
    accepted = await _sent(api, session_id, "go")
    await event(api, session_id, "ask", count=2)
    asked = [entry["data"] for entry in await events_named(api, session_id, "ask")]

    first = (await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]}))["ask"]
    assert first["interaction_id"] == asked[0]["ask_id"]
    await run_result(api, "interaction_answer", {"interaction_id": first["interaction_id"], "answer": "one"})
    second = (await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]}))[
        "ask"
    ]
    assert second["interaction_id"] == asked[1]["ask_id"]
    await run_result(api, "interaction_answer", {"interaction_id": second["interaction_id"], "answer": "two"})
    ended = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert ended["stopped"] is False
    await close(api, session_id)


async def test_the_read_waits_through_a_connect_ask_and_hands_the_confirm_ask_beside_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(
        api,
        uniq,
        tools=["connection_request"],
        kind_settings={
            "ask": {"question": "Use the new account?", "answer_format": "confirm"},
            "ask_beside": {"tool": "connection_request", "arguments": {"connector_id": SIGNIN_CONNECTOR}},
        },
    )
    accepted = await _sent(api, session_id, "go")
    await event(api, session_id, "ask", count=2)
    asked = [entry["data"] for entry in await events_named(api, session_id, "ask")]
    (connect,) = [data for data in asked if data["answer_format"] == "external"]
    assert connect["question"] == f"Connect {SIGNIN_KIND}"
    assert connect["url"] == f"{PUBLIC_BASE_URL}/connectors/{SIGNIN_CONNECTOR}?connect=1&ask={connect['ask_id']}"

    confirm = (await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]}))[
        "ask"
    ]
    assert confirm["answer_format"] == "confirm"
    await run_result(api, "interaction_answer", {"interaction_id": confirm["interaction_id"], "answer": True})
    assert await run_refused(
        api, "session_wait", session_id=session_id, input_id=accepted["input_id"]
    ) == _bound_refusal(accepted["input_id"])
    await state(api, session_id, "waiting")
    await close(api, session_id)


async def test_the_read_is_refused_inside_its_own_session_to_another_principal_and_on_an_input_it_does_not_hold(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    other = api.with_token(await provision_operator(sessions_stack, api, uniq))
    inside = await _session(
        api,
        uniq,
        tools=["session_wait"],
        kind_settings={
            "call_tool": "session_wait",
            "call_arguments": {"input_id": "any"},
            "own_session_argument": "session_id",
        },
    )
    await _sent(api, inside, "wait on yourself")
    reply = json.loads((await turn_reply(api, inside)).removeprefix("echo: "))
    assert reply == {"ok": False, "result": None, "error": "a session cannot wait on its own turn"}

    session_id = await _session(api, uniq)
    accepted = await _sent(api, session_id, "hi")
    assert await run_refused(other, "session_wait", session_id=session_id, input_id=accepted["input_id"]) == (
        404,
        f"session {session_id} is not yours or does not exist",
    )
    assert await run_refused(api, "session_wait", session_id=inside, input_id=accepted["input_id"]) == (
        404,
        f"input {accepted['input_id']} is not yours or does not exist",
    )
    await close(api, session_id)
    await close(api, inside)


async def test_an_answer_sent_as_an_input_is_the_next_turn_s_input_and_answers_no_ask(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    session_id = await _session(api, uniq, **_asking("Ship it?", answer_format="confirm"))
    first = await _sent(api, session_id, "go")
    ask = (await run_result(api, "session_wait", {"session_id": session_id, "input_id": first["input_id"]}))["ask"]

    sent_as_input = await _sent(api, session_id, "yes")
    assert sent_as_input["turn"] is None
    still = await run_result(api, "session_wait", {"session_id": session_id, "input_id": first["input_id"]})
    assert still["ask"]["interaction_id"] == ask["interaction_id"]

    await run_result(api, "interaction_answer", {"interaction_id": ask["interaction_id"], "answer": True})
    await run_result(api, "session_wait", {"session_id": session_id, "input_id": first["input_id"]})
    second = await run_result(api, "session_wait", {"session_id": session_id, "input_id": sent_as_input["input_id"]})
    assert second["turn"] == 2
    assert second["ask"]["interaction_id"] != ask["interaction_id"]
    await close(api, session_id)
