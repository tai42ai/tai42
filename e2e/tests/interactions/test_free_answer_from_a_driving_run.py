"""A ``free`` answer from a run driving the session: ``interaction_answer`` is the answer door's tool face.

The session's turn calls ``ask`` through its bridge with a ``free`` question and a ``schema``; the run driving the
session reads the ask through ``session_wait`` and answers it through ``interaction_answer``. An answer that misses the
``schema`` is refused with the door's own text — the route's refusal of the same answer — and the ask stays pending; a
conforming object is the bridge call's result ``{answer, reply_to, params}`` with ``answer`` that object, and the
turn goes on with it.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.session_log import turn_reply
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_refused, run_result

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

_APPROVAL = {
    "type": "object",
    "properties": {"approve": {"type": "boolean"}},
    "required": ["approve"],
    "additionalProperties": False,
}


async def test_a_free_answer_through_the_run_s_tool_is_checked_by_the_door_and_handed_to_the_call(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    question = {"question": "Approve the release?", "answer_format": "free", "schema": _APPROVAL}
    agent = await template(api, uniq, tools=["ask"], kind_settings={"call_tool": "ask", "call_arguments": question})
    session_id = await opened(api, agent)
    accepted = await run_result(api, "session_input", {"session_id": session_id, "text": "go"})
    ask = (await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]}))["ask"]
    assert ask["answer_format"] == "free"
    ask_id = ask["interaction_id"]

    missed = {"approve": "yes"}
    by_the_route = await refusal_of(api, "POST", f"/api/interactions/{ask_id}/answer", json={"answer": missed})
    by_the_tool = await run_refused(api, "interaction_answer", interaction_id=ask_id, answer=missed)
    assert by_the_route[0] == 400
    assert by_the_tool == by_the_route
    still = await run_result(api, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]})
    assert still["ask"]["interaction_id"] == ask_id

    answered = await run_result(api, "interaction_answer", {"interaction_id": ask_id, "answer": {"approve": True}})
    assert answered == {"interaction_id": ask_id, "status": "answered"}
    call = json.loads((await turn_reply(api, session_id)).removeprefix("echo: "))
    assert call == {
        "ok": True,
        "result": {"answer": {"approve": True}, "reply_to": None, "params": None},
        "error": None,
    }
    await close(api, session_id)
