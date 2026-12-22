"""An engine found gone under its holder: the kind reports it through ``rt.engine_gone``, the compute kept.

Inside a turn the report ends the turn as a stop ends it, under the cause ``engine gone`` where no other door stopped
it first, its asks withdrawn so, each open work closed ``background.lost {cause: "engine gone"}`` and the session's one
``error {code: "engine_gone"}`` at turn ``0`` in the turn's end write, the turn's ``usage`` reported with no frame and
no figure. Between turns the loss and the ``error`` are written at the report, an input whose step it cut dropped in
that write, and the engine is then started again under ``keep_running`` or shut down. A report during ``attach`` makes
its answer ``gone``; one during ``start`` is refused, failing the start; one during or after the holder's shutdown, a
second one, and one after the compute ended change nothing. A rewind whose engine ended inside it is refused with the
kind's text and finished by the next rewind to the same turn.

The fake kind's script names where it reports (``tai42_e2e_kinds.engine.EngineGonePoint``); what each write logged is
read from the stack's Postgres, one transaction time per write.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.api_routes import api_route, route_message, route_opened_session, route_reply
from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE, lose_the_holder
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.route_reply_texts import UNAVAILABLE_TEXT
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_files import engine_acts
from tai42_e2e.session_log import event, event_names, events_named, frames, input_reply, turn_reply
from tai42_e2e.session_rows import state, turn_row
from tai42_e2e.session_setup import close, opened, person, person_key, template
from tai42_e2e.session_store import pending_commands, stored_writes, written_commands
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine import ENGINE_GONE_TEXT
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

#: The session's one ``error`` of the engine's end the fake kind reports.
GONE_ERROR = (0, {"code": "engine_gone", "message": ENGINE_GONE_TEXT})

#: The ``usage`` of a turn the engine's end cut: no figure.
NO_FIGURES = {"input_tokens": None, "output_tokens": None, "cost_usd": None}

#: The refusal of an engine's end reported while the kind's ``start`` runs.
REPORTED_DURING_START = "engine_gone during start: an engine that ends before start returns is the start's failure"

#: The fake kind's refusal of a rewind its engine's end cut.
REWIND_CUT = "the engine ended inside the rewind: the workspace may have moved; a rewind to turn 1 finishes it"

#: The needs of a route-delivered message's session.
ROUTED = pytest.mark.needs("store:redis", "setting:conversations:redis")


async def _errors(api: ApiClient, session_id: str) -> list[tuple[int, dict[str, Any]]]:
    return [(frame["turn"], frame["data"]) for frame in await events_named(api, session_id, "error")]


def _write_of(stack: TaiStack, session_id: str, name: str) -> list[str]:
    """The names the last write logging ``name`` logged."""
    return [write for write in stored_writes(stack, session_id) if name in write][-1]


async def _the_loss(api: ApiClient, session_id: str) -> None:
    """Each work the session started closed lost ``engine gone``."""
    started = await events_named(api, session_id, "background.started")
    lost = await events_named(api, session_id, "background.lost")
    assert [frame["data"] for frame in lost] == [
        {"work_id": frame["data"]["work_id"], "cause": "engine gone"} for frame in started
    ]


async def _acts_reach(api: ApiClient, session_id: str, act: str, count: int) -> list[str]:
    """The fake engine's acts once ``act`` is among them ``count`` times."""

    async def reached() -> list[str] | None:
        acts = await engine_acts(api, session_id)
        return acts if acts.count(act) >= count else None

    return await wait_for_async(
        reached, deadline=SESSION_DEADLINE, message=f"session {session_id} never recorded {act} {count} times"
    )


async def test_a_report_inside_a_turn_ends_it_as_a_stop_with_the_loss_and_the_error_in_its_end_write(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"engine_gone_at": "turn", "background": True, "ask": {"question": "Go on?"}}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "deploy"})

    ended = await event(api, session_id, "turn.ended")
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "engine gone")
    (asked,) = await events_named(api, session_id, "ask")
    (withdrawn,) = await events_named(api, session_id, "ask.withdrawn")
    assert withdrawn["data"] == {"ask_id": asked["data"]["ask_id"], "cause": "engine gone"}
    await _the_loss(api, session_id)
    assert await _errors(api, session_id) == [GONE_ERROR]
    assert _write_of(sessions_stack, session_id, "turn.ended") == [
        "ask.withdrawn",
        "turn.ended",
        "background.lost",
        "error",
    ]
    (usage,) = await events_named(api, session_id, "usage")
    assert (usage.get("frame_id"), usage["data"]) == (None, NO_FIGURES)
    row = await turn_row(api, session_id, 1, ended=True)
    assert (row["inputTokens"], row["outputTokens"], row["costUsd"]) == (None, None, None), row
    detail = await state(api, session_id, "idle", compute="running")
    assert detail["usage"] == {"turns": 1, **NO_FIGURES}
    assert "session.failed" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_report_inside_the_engine_s_own_turn_ends_it_at_its_end_and_starts_the_engine_again(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {
        "engine_event": "noticed",
        "engine_gone_at": "engine_turn",
        "engine_gone_calls": [1],
        "background": True,
        "engine_ask": {"question": "Go on?"},
        "record_engine_acts": True,
    }
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))

    ended = await event(api, session_id, "turn.ended")
    assert (ended["turn"], ended["data"]["stopped"], ended["data"]["cause"]) == (1, True, "engine gone")
    asked = (await events_named(api, session_id, "ask"))[0]
    withdrawn = (await events_named(api, session_id, "ask.withdrawn"))[0]
    assert withdrawn["data"] == {"ask_id": asked["data"]["ask_id"], "cause": "engine gone"}
    await _the_loss(api, session_id)
    assert await _errors(api, session_id) == [GONE_ERROR]
    assert _write_of(sessions_stack, session_id, "background.lost") == [
        "ask.withdrawn",
        "turn.ended",
        "background.lost",
        "error",
    ]
    (usage,) = [frame for frame in await events_named(api, session_id, "usage") if frame["turn"] == 1]
    assert (usage.get("frame_id"), usage["data"]) == (None, NO_FIGURES)
    await _acts_reach(api, session_id, "start", 2)
    await close(api, session_id)


async def test_a_report_inside_the_stop_s_interrupt_keeps_the_stop_s_end_and_adds_the_loss_and_the_error(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"engine_gone_at": "interrupt", "hold": True, "worded_work": "before"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "background.started")

    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    ended = await event(api, session_id, "turn.ended")
    assert ended["data"]["stopped"] is True
    assert "cause" not in ended["data"]
    await _the_loss(api, session_id)
    assert await _errors(api, session_id) == [GONE_ERROR]
    assert _write_of(sessions_stack, session_id, "turn.ended") == ["turn.ended", "background.lost", "error"]
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_report_inside_the_interrupt_of_an_ask_expired_with_kill_keeps_the_kill_s_cause(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {
        "engine_gone_at": "interrupt",
        "worded_work": "before",
        "ask": {"question": "Still there?", "on_expiry": "kill", "expiry_seconds": 2},
    }
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "go"})

    ended = await event(api, session_id, "turn.ended")
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "ask expired")
    await _the_loss(api, session_id)
    assert await _errors(api, session_id) == [GONE_ERROR]
    assert _write_of(sessions_stack, session_id, "turn.ended")[-3:] == ["turn.ended", "background.lost", "error"]
    await close(api, session_id)


async def test_a_stop_read_while_a_report_ends_the_turn_is_done_at_that_one_end_named_engine_gone(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"engine_gone_at": "turn", "ask": {"question": "Go on?"}, "engine_gone_end_seconds": 5}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "deploy"})
    # Read as it arrives: a read of the log up to the stream's idle would return only after the slow end.
    arrived = api.sse_until_event(f"/api/sessions/{session_id}/events", "ask")
    (asked,) = [frame for frame in frames(await asyncio.wait_for(arrived, SESSION_DEADLINE)) if frame["event"] == "ask"]

    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    ended = await event(api, session_id, "turn.ended")
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "engine gone")
    withdrawn = await events_named(api, session_id, "ask.withdrawn")
    assert [frame["data"] for frame in withdrawn] == [{"ask_id": asked["data"]["ask_id"], "cause": "engine gone"}]
    await state(api, session_id, "idle")
    assert "stop" in written_commands(sessions_stack, session_id)
    assert [kind for kind, _ in pending_commands(sessions_stack, session_id) if kind == "stop"] == []
    await close(api, session_id)


@pytest.mark.parametrize("keep_running", [True, False])
async def test_a_report_between_turns_writes_the_loss_and_the_error_once_and_decides_the_engine(
    sessions_stack: TaiStack, uniq: Callable[[str], str], keep_running: bool
) -> None:
    api = person(sessions_stack, uniq)
    script = {
        "engine_gone_at": "between_turns",
        "engine_gone_calls": [1],
        "engine_gone_reports": 2,
        "background": True,
        "record_engine_acts": True,
    }
    session_id = await opened(api, await template(api, uniq, keep_running=keep_running, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "start"})

    await event(api, session_id, "error")
    await _the_loss(api, session_id)
    assert _write_of(sessions_stack, session_id, "error") == ["background.lost", "error"]
    await state(api, session_id, "idle")
    if keep_running:
        assert "shutdown" not in await _acts_reach(api, session_id, "start", 2)
    else:
        await _acts_reach(api, session_id, "shutdown", 1)
        assert await input_reply(api, session_id, "next") == "echo: next"
        assert (await engine_acts(api, session_id)).count("start") == 2
    assert await _errors(api, session_id) == [GONE_ERROR]
    await close(api, session_id)


async def _routed(
    stack: TaiStack, uniq: Callable[[str], str], script: dict[str, Any], **fields: Any
) -> tuple[ApiClient, str, str, str]:
    """A route-opened session of a template scripted ``script``, its first message ``first`` sent: the caller's
    client, the route, the session's id and the sender."""
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    route = uniq("engine-gone").replace("_", "-")
    await api_route(api, route, "agent", await template(api, uniq, kind_settings=script, **fields), key.key_id)
    sender = uniq("end-user")
    await route_message(api, route, sender, "first", wait_seconds=20)
    return api, route, await route_opened_session(api, route), sender


async def _dropped_unavailable(api: ApiClient, route: str, session_id: str) -> None:
    """The session's one input dropped ``engine gone``, its sender answered the route's ``unavailable`` text."""
    (dropped,) = await events_named(api, session_id, "input.dropped")
    assert dropped["data"]["cause"] == "engine gone"
    reply = await route_reply(api, route, f"session-{session_id}-input-{dropped['data']['input_id']}")
    assert reply["answer"] == UNAVAILABLE_TEXT


@ROUTED
@pytest.mark.parametrize("keep_running", [True, False])
async def test_a_report_inside_the_placement_drops_the_input_in_its_write_and_the_next_input_runs(
    ownership_stack: TaiStack, uniq: Callable[[str], str], keep_running: bool
) -> None:
    script = {"engine_gone_at": "place", "engine_gone_calls": [1], "record_engine_acts": True}
    api, route, session_id, sender = await _routed(ownership_stack, uniq, script, keep_running=keep_running)

    await event(api, session_id, "input.dropped")
    await _dropped_unavailable(api, route, session_id)
    assert await _errors(api, session_id) == [GONE_ERROR]
    assert sorted(_write_of(ownership_stack, session_id, "error")) == ["error", "input.dropped"]
    await state(api, session_id, "idle")
    if keep_running:
        assert await _acts_reach(api, session_id, "start", 2) == ["start", "place", "start"]
    else:
        assert await _acts_reach(api, session_id, "shutdown", 1) == ["start", "place", "shutdown"]

    await route_message(api, route, sender, "second", wait_seconds=20)
    assert await turn_reply(api, session_id) == "echo: second"
    if keep_running:
        assert await engine_acts(api, session_id) == ["start", "place", "start", "place"]
    else:
        # The turn ends with no open work and no keep_running: the engine is shut down after it.
        assert await _acts_reach(api, session_id, "shutdown", 2) == [
            "start",
            "place",
            "shutdown",
            "start",
            "place",
            "shutdown",
        ]
    assert (await event_names(api, session_id)).count("turn.started") == 1
    await close(api, session_id)


@ROUTED
async def test_a_report_from_the_kind_s_task_after_the_placement_drops_the_input_before_its_turn(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    script = {"engine_gone_at": "after_place", "engine_gone_calls": [1]}
    api, route, session_id, _ = await _routed(ownership_stack, uniq, script)

    await event(api, session_id, "input.dropped")
    await _dropped_unavailable(api, route, session_id)
    assert await _errors(api, session_id) == [GONE_ERROR]
    assert "turn.started" not in await event_names(api, session_id)
    await close(api, session_id)


@ROUTED
async def test_a_report_inside_a_placement_that_then_raises_drops_the_input_once_and_fails_alone(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    script = {
        "engine_gone_at": "place",
        "engine_gone_calls": [1],
        "fail_at": "place",
        "fail_calls": [1],
        "fail_text": "the token did not land",
    }
    api, route, session_id, _ = await _routed(ownership_stack, uniq, script)

    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "placement_failed", "message": "the token did not land"}
    await _dropped_unavailable(api, route, session_id)
    assert _write_of(ownership_stack, session_id, "session.failed") == ["session.failed"]
    names = await event_names(api, session_id)
    assert (names.count("session.failed"), names.count("input.dropped"), "turn.started" in names) == (1, 1, False)
    await close(api, session_id)


async def test_a_report_during_start_is_refused_and_fails_the_start(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"engine_gone_at": "start"}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})

    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "start_failed", "message": REPORTED_DURING_START}
    names = await event_names(api, session_id)
    assert ("error" in names, "turn.started" in names) == (False, False)
    await close(api, session_id)


@pytest.mark.parametrize("point", ["shutdown", "after_shutdown"])
async def test_a_report_during_or_after_the_holder_s_shutdown_changes_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str], point: str
) -> None:
    api = person(sessions_stack, uniq)
    script = {"engine_gone_at": point, "record_engine_acts": True}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    assert await input_reply(api, session_id, "one") == "echo: one"
    await _acts_reach(api, session_id, "shutdown", 1)

    assert await input_reply(api, session_id, "two") == "echo: two"
    names = await event_names(api, session_id)
    assert ("error" in names, "session.failed" in names) == (False, False)
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_a_report_after_the_compute_ended_with_a_failed_placement_changes_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {
        "engine_gone_at": "once_failed",
        "fail_at": "place",
        "fail_calls": [1],
        "fail_text": "the token did not land",
        "record_engine_acts": True,
    }
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})

    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "placement_failed", "message": "the token did not land"}
    (dropped,) = await events_named(api, session_id, "input.dropped")
    assert dropped["data"]["cause"] == "failed"
    await state(api, session_id, "failed", compute="none")
    assert await engine_acts(api, session_id) == ["start", "place"]
    names = await event_names(api, session_id)
    assert ("error" in names, "background.lost" in names) == (False, False)

    assert await input_reply(api, session_id, "back") == "echo: back"
    assert (await event_names(api, session_id)).count("session.failed") == 1
    await close(api, session_id)


async def test_a_report_after_the_kind_s_failure_between_turns_changes_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {
        "engine_gone_at": "once_failed",
        "background": True,
        "fail_at": "between_turns",
        "fail_calls": [1],
        "fail_code": "engine_lost",
        "fail_text": "the engine was lost",
    }
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "start"})

    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "engine_lost", "message": "the engine was lost"}
    await state(api, session_id, "failed")
    lost = await events_named(api, session_id, "background.lost")
    assert [frame["data"]["cause"] for frame in lost] == ["failed"]
    names = await event_names(api, session_id)
    assert (names.count("session.failed"), "error" in names) == (1, False)
    await close(api, session_id)


async def test_a_report_during_attach_over_the_open_turn_is_read_as_gone_with_the_kind_s_message(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {
        "engine_gone_at": "attach",
        "attach_state": "mid_turn",
        "hold": True,
        "worded_work": "before",
        "record_engine_acts": True,
    }
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "background.started")
    lose_the_holder(sessions_takeover_stack)

    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert (ended["data"]["stopped"], ended["data"]["cause"]) == (True, "worker lost")
    await _the_loss(api, session_id)
    # The open turn's end writes its own error beside the engine's.
    turn_lost = (1, {"code": "worker_lost", "message": "turn 1 was lost with its worker"})
    assert await _errors(api, session_id) == [turn_lost, GONE_ERROR]
    await state(api, session_id, "idle", deadline=TAKE_OVER_DEADLINE)
    await _acts_reach(api, session_id, "start", 2)
    await close(api, session_id)


async def test_a_report_during_attach_with_nothing_open_writes_the_kind_s_message_all_the_same(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"engine_gone_at": "attach", "attach_state": "idle"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    lose_the_holder(sessions_takeover_stack)

    await event(api, session_id, "error", deadline=TAKE_OVER_DEADLINE)
    assert await _errors(api, session_id) == [GONE_ERROR]
    await state(api, session_id, "idle", deadline=TAKE_OVER_DEADLINE)
    await close(api, session_id)


async def test_a_usage_with_no_frame_and_a_figure_fails_the_turn_with_its_error(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"malformed": "frameless_usage"}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})

    await event(api, session_id, "turn.ended")
    assert await _errors(api, session_id) == [
        (
            1,
            {
                "code": "event_refused",
                "message": f"kind {FAKE_KIND} emitted usage with no frame_id",
                "fails_turn": True,
            },
        )
    ]
    assert await events_named(api, session_id, "usage") == []
    await close(api, session_id)


@pytest.mark.parametrize("keep_running", [True, False])
async def test_a_rewind_whose_engine_ends_inside_it_is_refused_and_the_next_rewind_to_the_turn_finishes_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str], keep_running: bool
) -> None:
    api = person(sessions_stack, uniq)
    script = {
        "engine_gone_at": "rewind",
        "engine_gone_calls": [1],
        "fail_text": REWIND_CUT,
        "record_engine_acts": True,
    }
    session_id = await opened(api, await template(api, uniq, keep_running=keep_running, kind_settings=script))
    assert await input_reply(api, session_id, "one") == "echo: one"
    await state(api, session_id, "idle")

    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 1})
    await event(api, session_id, "error", count=2)
    assert await _errors(api, session_id) == [GONE_ERROR, (0, {"code": "rewind_refused", "message": REWIND_CUT})]
    assert "session.rewound" not in await event_names(api, session_id)
    await state(api, session_id, "idle")
    if keep_running:
        await _acts_reach(api, session_id, "start", 2)
    else:
        await _acts_reach(api, session_id, "shutdown", 2)

    await api.post(f"/api/sessions/{session_id}/rewind", json={"turn": 1})
    rewound = await event(api, session_id, "session.rewound")
    assert rewound["data"] == {"turn": 1, "files_restored": False}
    assert (await event_names(api, session_id)).count("session.rewound") == 1
    await close(api, session_id)
