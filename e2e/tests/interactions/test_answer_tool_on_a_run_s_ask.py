"""``interaction_answer`` on an ask of a run that is no session: a detached run of ``ask`` parks on its question,
a run the gates admit answers it through the tool with the door's answer, and the asking run resumes to its end with
that answer.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.pending_asks import pending_items
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import await_status, run_result, submit
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs("kind:interactions", "setting:tool:ask")


async def test_a_run_s_ask_answered_through_the_tool_is_the_door_s_answer_and_the_asking_run_resumes(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = sessions_stack.api()
    question = uniq("release-name")
    run_id = await submit(api, "ask", {"question": question})

    async def asked() -> dict[str, Any] | None:
        return next((item for item in await pending_items(api) if item["question"] == question), None)

    item = await wait_for_async(asked, deadline=20.0, message=f"the run's ask {question!r} never reached the list")
    interaction_id = item["interaction_id"]
    assert item["origin"] == run_id

    answered = await run_result(api, "interaction_answer", {"interaction_id": interaction_id, "answer": "acme-release"})
    assert answered == {"interaction_id": interaction_id, "status": "answered"}
    view = await await_status(api, run_id, "succeeded")
    assert view["result"]["answer"] == "acme-release"
