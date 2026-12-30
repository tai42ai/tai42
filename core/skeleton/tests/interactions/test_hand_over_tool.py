"""The hand-over called by a record kind of these tests' own: a tool target goes through the shared visit as it is
given, and an agent target's input is checked before a session is opened for it."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import ResumeItem, TakeItem, ToolHandOver, VisitAct, VisitOutcome
from tai42_contract.sessions import EMPTY_INPUT_REFUSAL, HandedInput, SessionInput
from tai42_contract.states import StateAttach, StateBinding

from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.interactions.hand_over import AgentTarget, SessionHandOver, hand_over
from tai42_skeleton.interactions.record_media_claims import RecordClaims
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim


async def _start(extras: Mapping[str, Any]) -> str:
    return "started"


async def _on_act(act: VisitAct) -> None:
    return None


async def test_a_fire_at_a_tool_goes_through_the_visit_with_what_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = VisitOutcome(action="started", kind="result", result="done")
    visits: list[dict[str, Any]] = []

    async def recorded_visit(**request: Any) -> VisitOutcome:
        visits.append(request)
        return outcome

    monkeypatch.setattr(hand_over_module, "visit", recorded_visit)
    binding = StateBinding(states=[StateAttach(state="status")])
    resume: list[ResumeItem | TakeItem] = [ResumeItem(id="i-1", payload="yes")]

    handed = await hand_over(
        ToolHandOver(
            target_name="beacon_tool",
            cancel=["i-0"],
            resume=resume,
            start=_start,
            extras={"tone": "plain"},
            state_binding=binding,
            binding_owner="alice",
            receives_outcome=False,
            on_act=_on_act,
        )
    )

    assert handed is outcome
    assert visits == [
        {
            "target_name": "beacon_tool",
            "cancel": ["i-0"],
            "resume": resume,
            "start": _start,
            "extras": {"tone": "plain"},
            "state_binding": binding,
            "binding_owner": "alice",
            "receives_outcome": False,
            "on_act": _on_act,
        }
    ]


_CLAIM = RecordKeyClaim(kind="schedule", name="morning", key="k-1")
_FILE_GONE = "media m1 is unknown, expired or not yours"


@pytest.fixture
def acts(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The hand-over's acts in ``order``; ``refuses`` has one of them refuse, ``serving`` is the key's session."""
    state: dict[str, Any] = {"order": [], "refuses": {}, "serving": None}

    def act(name: str, answer: Any = None) -> Any:
        async def acted(*_args: Any, **_named: Any) -> Any:
            state["order"].append(name)
            if name in state["refuses"]:
                raise state["refuses"][name]
            return state["serving"] if name == "serving" else answer

        return acted

    async def none_held(_input_id: str) -> None:
        return None

    async def stands(_target: AgentTarget) -> None:
        return None

    monkeypatch.setattr(hand_over_module, "_assert_target_stands", stands)
    monkeypatch.setattr(hand_over_module, "find_input", none_held)
    monkeypatch.setattr(hand_over_module, "caller", lambda: "alice")
    monkeypatch.setattr(hand_over_module, "serving_session", act("serving"))
    monkeypatch.setattr(hand_over_module, "opened_template", act("template", SimpleNamespace(kind="scripted")))
    monkeypatch.setattr(hand_over_module, "refuse_unread_attachments", act("kind"))
    monkeypatch.setattr(hand_over_module, "claim_record_media", act("claim", RecordClaims(made=("m1",))))
    monkeypatch.setattr(hand_over_module, "drop_record_claims", act("drop"))
    monkeypatch.setattr(hand_over_module, "fire_session_opened", act("open", "s-1"))
    monkeypatch.setattr(hand_over_module, "record_key_session_opened", act("open", "s-1"))
    monkeypatch.setattr(hand_over_module, "deliver_input", act("deliver", {"input_id": "in-1", "turn": 1}))
    return state


async def _fired(body: SessionInput, claim: RecordKeyClaim | None = None) -> HandedInput:
    return await hand_over(SessionHandOver(target=AgentTarget("beacon", claim), input_id="in-1", body=body))


_WITH_A_FILE = SessionInput(text="see", attachments=["m1"])


async def test_an_input_is_checked_before_a_session_is_opened_for_it(acts: dict[str, Any]) -> None:
    assert (await _fired(_WITH_A_FILE)).session_id == "s-1"
    assert acts["order"] == ["template", "kind", "claim", "drop", "open", "deliver"]


@pytest.mark.parametrize("claim", [None, _CLAIM], ids=["a session of its own", "the key's session"])
async def test_an_input_with_no_file_reads_nothing_before_the_open(
    acts: dict[str, Any], claim: RecordKeyClaim | None
) -> None:
    await _fired(SessionInput(text="see"), claim)
    assert acts["order"] == ["open", "deliver"]


async def test_a_file_for_a_key_a_session_serves_is_left_to_that_session_s_door(acts: dict[str, Any]) -> None:
    acts["serving"] = "s-1"
    await _fired(_WITH_A_FILE, _CLAIM)
    assert acts["order"] == ["serving", "open", "deliver"]


@pytest.mark.parametrize("claim", [None, _CLAIM], ids=["a session of its own", "the key's session"])
@pytest.mark.parametrize(
    ("body", "refuses", "text"),
    [
        (SessionInput(text=""), None, EMPTY_INPUT_REFUSAL),
        (_WITH_A_FILE, "kind", "kind scripted accepts no images"),
        (_WITH_A_FILE, "claim", _FILE_GONE),
    ],
    ids=["empty", "a file its kind cannot read", "a file that is gone"],
)
async def test_a_refused_input_opens_no_session(
    acts: dict[str, Any], claim: RecordKeyClaim | None, body: SessionInput, refuses: str | None, text: str
) -> None:
    if refuses is not None:
        acts["refuses"][refuses] = BadRequestError(text)
    with pytest.raises(BadRequestError, match=f"^{re.escape(text)}$"):
        await _fired(body, claim)
    assert "open" not in acts["order"]
