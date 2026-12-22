"""The answer door's tool face: ``interaction_answer`` answers through the door's one operation, its texts the door's.

A refusal is the tool error of the door's own words, its status left behind; the answer is the door's answer.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat, InteractionRequest

from tai42_skeleton.app.instance import build_app
from tai42_skeleton.routers import interactions as router

from ..._http_responses import response_error
from ._harness import _identity, _plain_request, _seed, _seed_addressed, make_request

ToolFace = Callable[[str, Any], Awaitable[dict[str, Any]]]


@pytest.fixture
def interaction_answer(wired: Any) -> Iterator[ToolFace]:
    """The builtin tool, imported with the handle bound as a deployment's start binds it."""
    with tai42_app.bound(build_app()):
        from tai42_skeleton.tools.builtin.interactions import interaction_answer as tool

        yield tool


async def test_the_tool_answers_the_ask_and_returns_the_door_s_answer(wired: Any, interaction_answer: ToolFace) -> None:
    await _seed_addressed(wired, "ad", "gad", "alice")
    with _identity(user_id="alice"):
        answered = await interaction_answer("ad", "go")
    assert answered == {"interaction_id": "ad", "status": "answered"}
    state = await wired.store.get_state(wired.fake, "ad")
    assert state is not None
    assert state.response is not None
    assert (state.response.answer, state.response.answered_by) == ("go", "alice")


async def test_a_free_answer_is_the_structured_value_as_given(wired: Any, interaction_answer: ToolFace) -> None:
    asked = _plain_request(wired.store, AnswerFormat.TEXT, iid="f1", audience="alice")
    free = InteractionRequest.model_validate(
        {**asked.model_dump(), "answer_format": AnswerFormat.FREE, "session": "session-1"}
    )
    await wired.store.add(wired.fake, free, idle_ttl=86400)
    with _identity(user_id="alice"):
        await interaction_answer("f1", {"approve": True, "n": 42})
    state = await wired.store.get_state(wired.fake, "f1")
    assert state is not None
    assert state.response is not None
    assert state.response.answer == {"approve": True, "n": 42}


@pytest.mark.parametrize(
    ("audience", "user_id", "owner", "is_admin", "words"),
    [
        ("alice", "bob", None, False, "interaction is addressed to another identity"),
        (None, "alice", None, False, "interaction is addressed to the administrators"),
    ],
    ids=["another-identity", "the-administrators"],
)
async def test_the_door_s_gate_refuses_in_its_own_words(
    wired: Any,
    interaction_answer: ToolFace,
    audience: str | None,
    user_id: str,
    owner: str | None,
    is_admin: bool,
    words: str,
) -> None:
    await _seed_addressed(wired, "ad", "gad", audience)
    with _identity(user_id=user_id, owner=owner, is_admin=is_admin), pytest.raises(ToolError) as refused:
        await interaction_answer("ad", "go")
    assert str(refused.value) == words


async def test_an_ask_answered_first_by_another_hand_is_refused(wired: Any, interaction_answer: ToolFace) -> None:
    await _seed_addressed(wired, "ad", "gad", "alice")
    with _identity(user_id="alice"):
        await interaction_answer("ad", "first")
        with pytest.raises(ToolError) as refused:
            await interaction_answer("ad", "second")
    assert str(refused.value) == "Interaction already answered"


async def test_an_answer_that_misses_the_format_is_refused_with_the_door_s_text(
    wired: Any, interaction_answer: ToolFace
) -> None:
    for iid in ("s1", "s2"):
        await wired.store.add(
            wired.fake,
            _plain_request(
                wired.store, AnswerFormat.SELECT, iid=iid, payload={"options": ["a", "b"]}, audience="alice"
            ),
            idle_ttl=86400,
        )
    with _identity(user_id="alice"):
        door = await router.answer(make_request("POST", path_params={"interaction_id": "s2"}, body=b'{"answer":"c"}'))
        with pytest.raises(ToolError) as refused:
            await interaction_answer("s1", "c")
    assert door.status_code == 400
    assert str(refused.value) == response_error(door)
    state = await wired.store.get_state(wired.fake, "s1")
    assert state is not None
    assert state.status == "pending"


async def test_an_external_ask_is_left_to_its_callback(wired: Any, interaction_answer: ToolFace) -> None:
    await _seed(wired)
    with _identity(user_id="alice", is_admin=True), pytest.raises(ToolError) as refused:
        await interaction_answer("i1", {"x": 1})
    assert str(refused.value) == "external interactions are answered via their callback URL"
