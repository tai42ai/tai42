"""``tai session`` as an operator runs it, on the fake kind: open, list, get, input, the acts and the files, each
command's print read back against what the server holds.

``open`` and ``fork`` print the new session's id alone, and its record under ``--json``; every refusal is the server's
text on stderr with exit ``1``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.manifests.sessions import SESSIONS_MEDIA_DOCUMENT_MAX_BYTES
from tai42_e2e.session_cli import person_cli
from tai42_e2e.session_files import file_put, session_file
from tai42_e2e.session_log import event, event_names, input_reply, turn_reply
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import table_fields, table_rows
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "cli")

#: A session's lease as a comparison of two reads takes it.
_LEASE = {"holder": None, "lease_until": None}


@pytest.mark.parametrize(
    ("default", "flags", "kept"),
    [
        (False, [], False),
        (False, ["--keep-running"], True),
        (True, [], True),
        (True, ["--no-keep-running"], False),
    ],
)
async def test_an_open_prints_the_id_alone_and_keeps_the_engine_up_as_its_flag_or_the_template_says(
    sessions_stack: TaiStack,
    uniq: Callable[[str], str],
    tmp_path: Path,
    default: bool,
    flags: list[str],
    kept: bool,
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    agent = await template(api, uniq, keep_running=default)
    printed = cli.printed("open", agent, *flags)
    (listed,) = (await api.get("/api/sessions"))["items"]
    assert printed == f"{listed['id']}\n"
    assert listed["keep_running"] is kept
    await event(api, listed["id"], "session.opened")
    await close(api, listed["id"])


async def test_an_open_at_a_version_prints_its_record_under_json(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    agent = await template(api, uniq)
    await api.post(f"/api/agents/{agent}/versions", json={"kind": FAKE_KIND, "instructions": "v2"})
    record = json.loads(cli.printed("open", agent, "--version", "1", json_flag=True))
    assert (record["agent"], record["agent_version"]) == (agent, 1)
    detail = await api.get(f"/api/sessions/{record['id']}")
    assert (detail["agent"], detail["agent_version"]) == (agent, 1)
    await event(api, record["id"], "session.opened")
    await close(api, record["id"])


async def test_the_list_s_table_names_each_session_s_fork_and_its_filters_narrow_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    agent = await template(api, uniq)
    source = await opened(api, agent)
    assert await input_reply(api, source, "hello") == "echo: hello"
    forked = (await api.post(f"/api/sessions/{source}/fork", json={"turn": 1}))["id"]
    await event(api, forked, "session.opened")
    other = await opened(api, await template(api, uniq))

    printed = cli.printed("list")
    assert printed.splitlines()[0].split() == [
        "id",
        "origin_key",
        "forked_from",
        "agent",
        "agent_version",
        "state",
        "compute",
        "opened_at",
        "last_turn_at",
    ]
    held = {row["id"]: row for row in (await api.get("/api/sessions"))["items"]}
    rows = {row["id"]: row for row in table_rows(printed)}
    assert rows.keys() == held.keys() == {source, forked, other}
    assert rows[source] == {
        "id": source,
        "origin_key": "",
        "forked_from": "",
        "agent": agent,
        "agent_version": "1",
        "state": "idle",
        "compute": held[source]["compute"],
        "opened_at": held[source]["opened_at"],
        "last_turn_at": held[source]["last_turn_at"],
    }
    assert json.loads(rows[forked]["forked_from"]) == {"session": source, "turn": 1}

    assert {row["id"] for row in table_rows(cli.printed("list", "--agent", agent))} == {source, forked}
    await close(api, other)
    await state(api, other, "closed")
    assert [row["id"] for row in table_rows(cli.printed("list", "--state", "closed"))] == [other]
    listed = json.loads(cli.printed("list", "--state", "idle", json_flag=True))
    assert {row["id"] for row in listed["items"]} == {source, forked}
    for session_id in (source, forked):
        await close(api, session_id)


async def test_a_get_prints_the_record_its_compute_and_its_usage(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    await input_reply(api, session_id, "hello")
    detail = await api.get(f"/api/sessions/{session_id}")
    record = json.loads(cli.printed("get", session_id, json_flag=True))
    # The holder renews its lease between the two reads.
    assert {**record, **_LEASE} == {**detail, **_LEASE}
    fields = table_fields(cli.printed("get", session_id))
    assert fields.keys() == detail.keys()
    assert (fields["id"], fields["state"], fields["compute"]) == (session_id, "idle", detail["compute"])
    assert json.loads(fields["usage"]) == detail["usage"]
    await close(api, session_id)


async def test_an_input_sends_its_text_its_attached_files_and_the_text_piped_to_it(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    for name in ("notes.txt", "more.txt"):
        (tmp_path / name).write_text(f"the text of {name}\n")

    sent = json.loads(
        cli.printed("input", session_id, "read", "--attach", "notes.txt", "--attach", "more.txt", json_flag=True)
    )
    assert await turn_reply(api, session_id) == (
        "echo: read [.inbox/1/notes.txt text/plain] [.inbox/1/more.txt text/plain]"
    )
    assert (await event(api, session_id, "input.received"))["data"]["input_id"] == sent["input_id"]
    assert await session_file(api, session_id, ".inbox/1/more.txt") == b"the text of more.txt\n"

    cli.printed("input", session_id, "-", stdin="from a pipe")
    assert await turn_reply(api, session_id, count=2) == "echo: from a pipe"
    await close(api, session_id)


async def test_an_input_one_of_whose_files_is_refused_sends_nothing(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    (tmp_path / "notes.txt").write_text("kept within the bound\n")
    (tmp_path / "long.txt").write_bytes(b"x" * (SESSIONS_MEDIA_DOCUMENT_MAX_BYTES + 1))
    refusal = cli.refused("input", session_id, "read", "--attach", "notes.txt", "--attach", "long.txt")
    assert f"the file exceeds the media read bound ({SESSIONS_MEDIA_DOCUMENT_MAX_BYTES} bytes)" in refusal
    assert "input.received" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_stop_ends_the_running_turn_and_a_close_under_it_takes_force(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    assert "no turn is running or waiting" in cli.refused("stop", session_id)

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")
    assert json.loads(cli.printed("stop", session_id, json_flag=True)) == {"turn": 1}
    assert (await event(api, session_id, "turn.ended"))["data"]["stopped"] is True

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long again"})
    await event(api, session_id, "turn.started", count=2)
    assert "a turn is running; close with force to stop it" in cli.refused("close", session_id)
    closed = json.loads(cli.printed("close", session_id, "--force", json_flag=True))
    assert closed["id"] == session_id
    assert (await event(api, session_id, "session.closed"))["data"]["forced"] is True


async def test_a_version_move_goes_to_the_active_version_and_back_to_the_version_named(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    agent = await template(api, uniq)
    session_id = await opened(api, agent)
    await api.post(f"/api/agents/{agent}/versions", json={"kind": FAKE_KIND, "instructions": "v2"})
    for count, (named, moved) in enumerate([([], {"from": 1, "to": 2}), (["1"], {"from": 2, "to": 1})], start=1):
        record = json.loads(cli.printed("agent-version", session_id, *named, json_flag=True))
        assert record["id"] == session_id
        assert (await event(api, session_id, "session.agent_version", count=count))["data"] == moved
    assert "has no version 9" in cli.refused("agent-version", session_id, "9")
    await close(api, session_id)


async def test_a_fork_prints_the_new_id_alone_its_record_under_json_and_a_rewind_drops_the_turn(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    source = await opened(api, await template(api, uniq))
    for text in ("one", "two"):
        await input_reply(api, source, text)

    forked = cli.printed("fork", source, "2").removesuffix("\n")
    await event(api, forked, "session.opened")
    assert (await api.get(f"/api/sessions/{forked}"))["forked_from"] == {"session": source, "turn": 2}
    record = json.loads(cli.printed("fork", source, json_flag=True))
    await event(api, record["id"], "session.opened")
    assert record["forked_from"] == {"session": source, "turn": None}

    rewound = json.loads(cli.printed("rewind", source, "2", json_flag=True))
    assert rewound["id"] == source
    assert (await event(api, source, "session.rewound"))["data"]["turn"] == 2
    assert "turn 2 is not in the conversation" in cli.refused("rewind", source, "2")
    for session_id in (source, forked, record["id"]):
        await close(api, session_id)


async def test_a_file_goes_into_the_workspace_and_comes_back(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    content = bytes(range(256)) * 8
    (tmp_path / "local.bin").write_bytes(content)

    put = json.loads(cli.printed("files", "put", session_id, "local.bin", "kept/remote.bin", json_flag=True))
    assert put == {"path": "kept/remote.bin", "bytes": len(content)}
    assert await session_file(api, session_id, "kept/remote.bin") == content

    assert cli.printed("files", "get", session_id, "kept/remote.bin") == "kept/remote.bin -> remote.bin\n"
    assert (tmp_path / "remote.bin").read_bytes() == content
    got = json.loads(cli.printed("files", "get", session_id, "kept/remote.bin", "named.bin", json_flag=True))
    assert got == {"path": "kept/remote.bin", "local": "named.bin"}
    assert (tmp_path / "named.bin").read_bytes() == content

    assert "absent.txt is not in the workspace" in cli.refused("files", "get", session_id, "absent.txt")
    assert not (tmp_path / "absent.txt").exists()
    await close(api, session_id)


async def test_a_directory_goes_into_the_workspace_is_listed_and_comes_back_over_what_stands_there(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api, cli = person_cli(sessions_stack, uniq, tmp_path)
    session_id = await opened(api, await template(api, uniq))
    local = tmp_path / "local"
    (local / "nested").mkdir(parents=True)
    (local / "top.txt").write_text("top\n")
    (local / "nested" / "deep.txt").write_text("deep\n")

    assert json.loads(cli.printed("files", "put", session_id, "local", "remote", json_flag=True))["path"] == "remote"
    assert await session_file(api, session_id, "remote/top.txt") == b"top\n"
    assert await session_file(api, session_id, "remote/nested/deep.txt") == b"deep\n"

    printed = cli.printed("files", "list", session_id, "remote")
    assert printed.splitlines()[0].split() == ["name", "kind", "bytes", "modified_at"]
    rows = {row["name"]: row for row in table_rows(printed)}
    assert {name: row["kind"] for name, row in rows.items()} == {"top.txt": "file", "nested": "dir"}
    assert rows["top.txt"]["bytes"] == "4"
    root = json.loads(cli.printed("files", "list", session_id, json_flag=True))
    assert "remote" in {entry["name"] for entry in root}

    await file_put(api, session_id, "remote/nested/deep.txt", b"deeper\n")
    back = tmp_path / "back"
    back.mkdir()
    (back / "top.txt").write_text("standing\n")
    (back / "own.txt").write_text("own\n")
    assert cli.printed("files", "get", session_id, "remote", "back") == "remote -> back\n"
    found = {str(path.relative_to(back)): path.read_text() for path in back.rglob("*") if path.is_file()}
    assert found == {"top.txt": "top\n", "nested/deep.txt": "deeper\n", "own.txt": "own\n"}
    await close(api, session_id)
