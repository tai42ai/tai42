"""``tai session attach`` at a terminal, on the fake kind: each event one line a person reads, or one JSON line under
``--json``; a typed line sent as a message and Ctrl-C the stop, then the detach; the place kept between two runs, left
by ``--from-start`` and dropped once a closed session's history has printed; a lost connection taken up again from the
last event printed, or given up after the reconnects its options allow.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.session_cli import SessionCli, person_cli
from tai42_e2e.session_log import event, events, input_reply, turn_reply
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai
from tai42_e2e.tcprelay import TcpRelay

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "cli")

#: What the attach prints of a Ctrl-C with no turn to stop: the server's refusal.
NOTHING_TO_STOP = "no turn is running or waiting\n"


def _start(frame: dict[str, Any]) -> str:
    """What the printed line of a logged event starts with."""
    return f"{frame['at']} #{frame['turn']} {frame['event']}"


def _json_frames(printed: str) -> list[dict[str, Any]]:
    """The event of each JSON line the attach printed, the line's ``id`` and ``event`` the event's own."""
    lines = [json.loads(line) for line in printed.splitlines()]
    assert [(line["id"], line["event"]) for line in lines] == [
        (str(line["data"]["seq"]), line["data"]["event"]) for line in lines
    ]
    return [line["data"] for line in lines]


async def test_a_closed_session_s_history_prints_a_line_per_event_and_prints_whole_again(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq, kind_settings={"engine_tool": True}))
    await input_reply(api, session_id, "hello")
    await close(api, session_id)
    await state(api, session_id, "closed")
    logged = await events(api, session_id)
    by_name = {frame["event"]: frame for frame in logged}

    printed = cli.printed("attach", session_id)
    lines = printed.splitlines()
    result = lines.index(f"{_start(by_name['tool.result'])} engine_lookup ok") + 1
    assert lines.pop(result) == '"tooled"'
    assert len(lines) == len(logged)
    assert all(line.startswith(_start(frame)) for line, frame in zip(lines, logged, strict=True))
    summaries = {
        "input.received": f"[{by_name['input.received']['data']['door']}] hello",
        "turn.started": f"input={by_name['input.received']['data']['input_id']}",
        "tool.call": "engine_lookup {}",
        "message.final": "echo: hello",
        "usage": f"in=1 out=1 cost={by_name['usage']['data']['cost_usd']}",
        "turn.ended": f"duration={by_name['turn.ended']['data']['duration_ms']}ms",
    }
    for name, summary in summaries.items():
        assert f"{_start(by_name[name])} {summary}" in lines

    assert cli.printed("attach", session_id) == printed
    assert _json_frames(cli.printed("attach", session_id, json_flag=True)) == logged


async def test_a_typed_line_starts_a_turn_its_deltas_grow_one_line_and_ctrl_c_stops_it_then_detaches(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    script = {"hold": True, "deltas": True, "reply_prefix": ""}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    with cli.attached(session_id) as attach:
        attach.wait_printed(" session.opened ")
        attach.type_line("streamed")
        attach.wait_printed(" turn.started ")
        attach.interrupt()
        attach.wait_printed("ms stopped\n")
        attach.interrupt()
        ended = attach.ended()
    assert ended.returncode == 0, ended.stderr
    by_name = {frame["event"]: frame for frame in await events(api, session_id)}
    assert by_name["input.received"]["data"]["text"] == "streamed"
    lines = ended.stdout.splitlines()
    (delta,) = [line for line in lines if " message.delta " in line]
    assert delta.endswith(" #1 message.delta streamed")
    # The deltas were the whole of the message, so its final repeats no text.
    assert lines[lines.index(delta) + 1] == _start(by_name["message.final"])
    assert (
        lines[-1]
        == f"{_start(by_name['turn.ended'])} duration={by_name['turn.ended']['data']['duration_ms']}ms stopped"
    )
    await state(api, session_id, "idle")
    await close(api, session_id)


async def test_the_next_attach_prints_what_is_new_and_from_start_the_whole_history(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    await input_reply(api, session_id, "one")
    first = await events(api, session_id)
    with cli.attached(session_id) as attach:
        attach.wait_printed(_start(first[-1]))
        attach.interrupt()
        ended = attach.ended()
    assert (ended.returncode, ended.stderr) == (0, NOTHING_TO_STOP)
    assert len(ended.stdout.splitlines()) == len(first)

    await input_reply(api, session_id, "two")
    logged = await events(api, session_id)
    for options, wanted in (([], logged[len(first) :]), (["--from-start"], logged)):
        with cli.attached(session_id, *options, json_flag=True) as attach:
            attach.wait_printed(f'{{"id": "{logged[-1]["seq"]}", ')
            attach.interrupt()
            ended = attach.ended()
        assert (ended.returncode, ended.stderr) == (0, NOTHING_TO_STOP)
        assert _json_frames(ended.stdout) == wanted
    await close(api, session_id)


async def test_an_ask_prints_the_command_that_answers_it_and_the_turn_goes_on(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq, kind_settings={"ask": {"question": "Which branch?"}}))
    with cli.attached(session_id) as attach:
        attach.type_line("go")
        asked = await event(api, session_id, "ask")
        ask_id = asked["data"]["ask_id"]
        answering = ("interactions", "answer", ask_id, "--answer")
        attach.wait_printed(
            f"{_start(asked)} {ask_id} text: Which branch?\nanswer with: tai {' '.join(answering)} <json>\n"
        )
        answered = run_tai(cli.origin, cli.key.token, tmp_path, *answering, '"main"')
        assert answered.returncode == 0, answered.stderr
        ask_ended = await event(api, session_id, "ask.answered")
        attach.wait_printed(f"{_start(ask_ended)} {ask_id} by={ask_ended['data']['by']}\n")
        attach.wait_printed(_start(await event(api, session_id, "turn.ended")))
        attach.interrupt()
        assert attach.ended().returncode == 0
    assert '"main"' in await turn_reply(api, session_id)
    await close(api, session_id)


async def test_a_lost_connection_is_taken_up_again_after_the_last_event_printed(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, direct = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    with TcpRelay(sessions_stack.host, sessions_stack.port_a) as relay:
        cli = SessionCli(f"http://{relay.listen_host}:{relay.port}", direct.key, tmp_path)
        options = ("--reconnect-interval", "0.2", "--reconnect-attempts", "1000")
        with cli.attached(session_id, *options, json_flag=True) as attach:
            attach.wait_printed('"session.opened"')
            relay.sever()
            await input_reply(api, session_id, "while away")
            logged = await events(api, session_id)
            relay.restore()
            attach.wait_printed(f'{{"id": "{logged[-1]["seq"]}", ')
            attach.interrupt()
            ended = attach.ended()
    assert ended.returncode == 0, ended.stderr
    assert _json_frames(ended.stdout) == logged
    await close(api, session_id)


async def test_a_connection_that_stays_lost_ends_the_attach_after_its_reconnects(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, direct = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    with TcpRelay(sessions_stack.host, sessions_stack.port_a) as relay:
        cli = SessionCli(f"http://{relay.listen_host}:{relay.port}", direct.key, tmp_path)
        with cli.attached(session_id, "--reconnect-interval", "0.2", "--reconnect-attempts", "2") as attach:
            attach.wait_printed(" session.opened ")
            relay.sever()
            ended = attach.ended()
    assert (ended.returncode, ended.stderr) == (1, "connection lost after 2 attempts\n")
    await close(api, session_id)
