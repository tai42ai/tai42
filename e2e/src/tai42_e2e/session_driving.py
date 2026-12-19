"""What the e2e sets drive a session with: a person's client, a template of the fake kind, a session whose turns call
the tool each input names and the call one makes, the log's reads, its row in the sessions index and a turn's row in
the runs index, the log, the commands written for it and its state as the stack's store holds them, the fake engine's
refused turn, the loss and the graceful stop of the worker holding a session, the sandbox probe's acts on its compute,
a file uploaded through the media door, and an api conversation route that delivers to a session and its messages."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, LiteralString

from tai42_e2e.accounts_flow import invite_accept_login
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.mcp import McpClient
from tai42_e2e.pending_asks import pending_ids
from tai42_e2e.runs_index import row_of
from tai42_e2e.seeding import SeededKey, seed_editor_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.waiting import wait_for, wait_for_async, wait_for_each_async
from tai42_e2e_fixtures import sandbox_switches
from tai42_e2e_kinds.engine_state import ATTACHED_FILE, ENGINE_ACTS_FILE
from tai42_e2e_kinds.host_signals import read_opened
from tai42_e2e_kinds.names import FAKE_KIND

#: How long a session's act is waited for on its log.
SESSION_DEADLINE = 30.0

#: How long a take-over is waited for: the respawn, the lease's lapse and a walk.
TAKE_OVER_DEADLINE = 90.0

#: How long a worker's graceful stop runs before it is killed: the server's own cap on the requests it still serves,
#: then the app's stop, the holders' bound among it.
STOP_GRACE = 60.0

#: The workspace itself as a files route's ``{path}``: its dot segment percent-encoded, since a client drops a bare
#: ``.`` segment from a URL (RFC 3986 § 5.2.4) and the route would get no path.
WORKSPACE_ROOT = "%2E"

#: The line the server writes as the app's stop begins; the app tells each of its holders at once after it.
APP_STOP_LINE = "Waiting for application shutdown."

#: The password an account the sets sign in sets and signs in with.
ACCOUNT_PASSWORD = "session-owner-password-1"

#: The fake kind's script that makes a turn answer the names of the credentials it was handed, each with its way.
REPORT_CREDENTIALS = {"report_credentials": True}

#: The fake kind's script that makes each turn call the tool its input names, with the arguments it names.
INPUT_CALLS = {"input_calls": True}


def person_key(stack: TaiStack, uniq: Callable[[str], str]) -> SeededKey:
    """An editor-role account no accounts provider claims, and a seeded key of its own."""
    owner = uniq("session-owner").replace("_", "-")
    return seed_editor_principal(stack.infra, stack.resources, owner_id=owner, key_id=f"{owner}-key")


def person(stack: TaiStack, uniq: Callable[[str], str]) -> ApiClient:
    """An editor-role account acting through a seeded key of its own."""
    return person_key(stack, uniq).api(stack.base_url())


async def account(stack: TaiStack, uniq: Callable[[str], str], *, role: str = "editor") -> tuple[str, ApiClient]:
    """A ``role`` account signed in, acting through its own login: its user id and its client."""
    root = stack.api()
    email = f"{uniq('session-owner')}@e2e.test"
    user_id, token = await invite_accept_login(
        root, ApiClient(stack.base_url()), email=email, role=role, password=ACCOUNT_PASSWORD
    )
    return user_id, root.with_token(token)


async def template(api: ApiClient, uniq: Callable[[str], str], **fields: Any) -> str:
    """A template of the fake kind, its script in ``kind_settings``; its name."""
    name = uniq("assistant").replace("_", "-")
    body = {"name": name, "kind": FAKE_KIND, "instructions": "Answer in one line.", **fields}
    await api.post("/api/agents", json=body)
    return name


async def calling_session(api: ApiClient, uniq: Callable[[str], str], tools: Any) -> str:
    """A session whose turns call the tool each input names, its template's ``tools`` those given; its id."""
    return await opened(api, await template(api, uniq, tools=tools, kind_settings=INPUT_CALLS))


def switch_image(uniq: Callable[[str], str], switch: str) -> str:
    """An image whose name orders the fake provider's ``switch`` over the set's own environment."""
    return sandbox_switches.switch_image(switch, uniq("env").replace("_", "-"))


async def opened(api: ApiClient, agent: str, **body: Any) -> str:
    """A session of ``agent`` opened to its ``session.opened``; its id."""
    session_id = str((await api.post("/api/sessions", json={"agent": agent, **body}))["id"])
    await event(api, session_id, "session.opened")
    return session_id


def media_upload(name: str, mime: str, data: bytes) -> tuple[bytes, dict[str, str]]:
    """A ``POST /api/media`` body of one file and its headers."""
    boundary = "e2e-media-boundary"
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode()
        + data
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


async def uploaded_media(api: ApiClient, name: str, mime: str, data: bytes) -> str:
    """Upload ``data`` as the caller's file ``name`` through the media door; its media id."""
    body, headers = media_upload(name, mime, data)
    uploaded = await api.request_raw("POST", "/api/media", content=body, headers=headers)
    assert uploaded.status_code == 200, uploaded.text
    return str(uploaded.json()["data"]["media_id"])


def frames(body: str) -> list[dict[str, Any]]:
    """The frames of an attach's body."""
    return [json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")]


async def events(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The session's log as its owner's attach replays it, read until the stream goes idle or ends."""
    return frames(await api.sse_until_idle(f"/api/sessions/{session_id}/events"))


async def logged_until[T](
    api: ApiClient,
    session_id: str,
    wanted: Callable[[list[dict[str, Any]]], T | None],
    *,
    deadline: float = SESSION_DEADLINE,
    message: str,
) -> T:
    """The first answer other than ``None`` ``wanted`` gives on the session's log as its owner's attach sends it,
    judged at each frame on the frames sent so far, waited for up to ``deadline`` seconds."""
    logged: list[dict[str, Any]] = []

    def judged(frame: dict[str, Any]) -> T | None:
        logged.append(frame)
        return wanted(logged)

    return await wait_for_each_async(
        api.sse_data(f"/api/sessions/{session_id}/events"), judged, deadline=deadline, message=message
    )


async def event_names(api: ApiClient, session_id: str) -> list[str]:
    """The name of each event of the session's log, in order."""
    return [frame["event"] for frame in await events(api, session_id)]


async def events_named(api: ApiClient, session_id: str, name: str) -> list[dict[str, Any]]:
    """Each frame of the session's log named ``name``, in order."""
    return [frame for frame in await events(api, session_id) if frame["event"] == name]


def engine_turns(logged: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``turn.started`` frames of ``logged`` whose turn the engine opened."""
    return [
        frame
        for frame in logged
        if frame["event"] == "turn.started" and frame["data"].get("origin", {}).get("source") == "engine"
    ]


async def input_ids(api: ApiClient, session_id: str, count: int) -> dict[str, str]:
    """Each logged input's id by its text, once ``count`` are logged."""

    def received(logged: list[dict[str, Any]]) -> dict[str, str] | None:
        echoes = [frame for frame in logged if frame["event"] == "input.received"]
        return {frame["data"]["text"]: frame["data"]["input_id"] for frame in echoes} if len(echoes) >= count else None

    return await logged_until(api, session_id, received, message=f"{count} inputs never reached {session_id}")


async def engine_turn_final(api: ApiClient, session_id: str) -> dict[str, Any]:
    """The ``message.final`` of the session's first engine-originated turn, once it is logged."""

    def final(logged: list[dict[str, Any]]) -> dict[str, Any] | None:
        opened_by_engine = {frame["turn"] for frame in engine_turns(logged)}
        finals = [frame for frame in logged if frame["event"] == "message.final" and frame["turn"] in opened_by_engine]
        return finals[0] if finals else None

    return await logged_until(api, session_id, final, message=f"{session_id} logged no engine turn's final")


async def event(
    api: ApiClient, session_id: str, name: str, *, count: int = 1, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The ``count``-th event ``name`` of the session's log, waited for up to ``deadline`` seconds."""

    def nth(logged: list[dict[str, Any]]) -> dict[str, Any] | None:
        named = [frame for frame in logged if frame["event"] == name]
        return named[count - 1] if len(named) >= count else None

    return await logged_until(
        api, session_id, nth, deadline=deadline, message=f"session {session_id} never logged {name}"
    )


async def event_after_close(
    api: ApiClient, session_id: str, name: str, *, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The first event ``name`` of a ``closed`` session's log, waited for up to ``deadline`` seconds: an attach to a
    closed session replays its log and ends, so an event its holder logs after the close is read by replaying the log
    again until it holds one."""

    async def logged() -> dict[str, Any] | None:
        return next((frame for frame in await events(api, session_id) if frame["event"] == name), None)

    return await wait_for_async(logged, deadline=deadline, message=f"closed session {session_id} never logged {name}")


async def state(
    api: ApiClient, session_id: str, wanted: str, *, compute: str | None = None, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The session's detail once it reads ``wanted``, and its compute ``compute`` where one is given, waited for up to
    ``deadline`` seconds."""

    async def reached() -> dict[str, Any] | None:
        detail = await api.get(f"/api/sessions/{session_id}")
        return detail if detail["state"] == wanted and compute in (None, detail["compute"]) else None

    outcome = wanted if compute is None else f"{wanted} with its compute {compute}"
    return await wait_for_async(reached, deadline=deadline, message=f"session {session_id} never reached {outcome}")


async def final_text(api: ApiClient, session_id: str, turn: int) -> str:
    """The text of turn ``turn``'s ``message.final``."""
    (final,) = [frame for frame in await events_named(api, session_id, "message.final") if frame["turn"] == turn]
    return str(final["data"]["text"])


async def turn_row(api: ApiClient, session_id: str, number: int, *, ended: bool = False) -> dict[str, Any]:
    """Turn ``number``'s row of the session in the runs index, once it is listed and, with ``ended``, once it records
    the turn's end."""
    return await row_of(api, f"turn-{session_id}-{number}", ended=ended)


async def turn_row_connections(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The ``connections`` turn 1's run row records."""
    return list((await turn_row(api, session_id, 1)).get("connections") or [])


async def credentials_handed(api: ApiClient, agent: str) -> tuple[str, dict[str, str | None]]:
    """A session of ``agent`` (scripted ``REPORT_CREDENTIALS``) run for one turn: its id and the credentials the turn
    reported."""
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "credentials"})
    await state(api, session_id, "idle")
    return session_id, json.loads(await final_text(api, session_id, 1))


async def engine_turn_refused(api: ApiClient, session_id: str, message: str, signal_dir: Path) -> None:
    """Assert the fake engine's turn refused: its command not applied at turn ``0`` with ``message``, its ``open_turn``
    call (answered to ``signal_dir``) raising it, and no engine-originated ``turn.started``."""
    refused = await event(api, session_id, "error")
    assert (refused["turn"], refused["data"]) == (0, {"code": "engine_turn_refused", "message": message})
    (opened_turn,) = wait_for(lambda: read_opened(str(signal_dir)), deadline=30.0, message="open_turn never answered")
    assert opened_turn.raised is not None
    assert message in opened_turn.raised
    assert engine_turns(await events(api, session_id)) == []


def _ended_turn_text(logged: list[dict[str, Any]], turn: int) -> str | None:
    """The text of turn ``turn``'s ``message.final`` once ``logged`` holds the turn's ``turn.ended``."""
    if not any(frame["event"] == "turn.ended" and frame["turn"] == turn for frame in logged):
        return None
    (final,) = [frame for frame in logged if frame["event"] == "message.final" and frame["turn"] == turn]
    return str(final["data"]["text"])


async def turn_reply(api: ApiClient, session_id: str, *, count: int = 1, deadline: float = SESSION_DEADLINE) -> str:
    """The final text of the session's ``count``-th turn, its start and its end waited for up to ``deadline``
    seconds."""

    def replied(logged: list[dict[str, Any]]) -> str | None:
        started = [frame for frame in logged if frame["event"] == "turn.started"]
        return _ended_turn_text(logged, started[count - 1]["turn"]) if len(started) >= count else None

    return await logged_until(
        api, session_id, replied, deadline=deadline, message=f"session {session_id} never ended turn {count}"
    )


def _input_turn_number(logged: list[dict[str, Any]], input_id: str) -> int | None:
    """The number of the turn input ``input_id`` started, once ``logged`` holds its ``turn.started``."""
    started = [
        frame["turn"]
        for frame in logged
        if frame["event"] == "turn.started" and frame["data"].get("input_id") == input_id
    ]
    return int(started[0]) if started else None


async def input_turn(api: ApiClient, session_id: str, input_id: str, *, deadline: float = SESSION_DEADLINE) -> int:
    """The number of the turn input ``input_id`` started, its start waited for up to ``deadline`` seconds."""
    return await logged_until(
        api,
        session_id,
        lambda logged: _input_turn_number(logged, input_id),
        deadline=deadline,
        message=f"session {session_id} never started the turn of input {input_id}",
    )


async def input_reply(api: ApiClient, session_id: str, text: str, *, deadline: float = SESSION_DEADLINE) -> str:
    """The final text of the turn the input ``text`` starts, its start and its end waited for up to ``deadline``
    seconds."""
    input_id = (await api.post(f"/api/sessions/{session_id}/input", json={"text": text}))["input_id"]

    def replied(logged: list[dict[str, Any]]) -> str | None:
        number = _input_turn_number(logged, input_id)
        return None if number is None else _ended_turn_text(logged, number)

    return await logged_until(
        api, session_id, replied, deadline=deadline, message=f"session {session_id} never ended the turn of {text!r}"
    )


async def turn_tool_call(api: ApiClient, session_id: str, tool: str, /, **arguments: Any) -> dict[str, Any]:
    """The bridge call of ``tool`` with ``arguments`` the calling session's next turn makes, as its engine reports
    it."""
    return json.loads(await input_reply(api, session_id, json.dumps({"tool": tool, "arguments": arguments})))


async def listed_row(api: ApiClient, session_id: str) -> dict[str, Any]:
    """The session's one row as the sessions index lists it, apart from its detail."""
    [row] = [row for row in (await api.get("/api/sessions"))["items"] if row["id"] == session_id]
    return row


async def session_compute(api: ApiClient, session_id: str) -> str:
    """The session's compute as its detail reads it."""
    return str((await api.get(f"/api/sessions/{session_id}"))["compute"])


async def session_file(api: ApiClient, session_id: str, path: str) -> bytes:
    """What the files door serves of the workspace file ``path``; the read is answered ``200``."""
    got = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{path}")
    assert got.status_code == 200, got.text
    return got.content


async def file_put(api: ApiClient, session_id: str, path: str, data: bytes) -> None:
    """Write ``data`` to the workspace file ``path`` through the files door; the write is answered ``200``."""
    put = await api.request_raw("PUT", f"/api/sessions/{session_id}/files/{path}", content=data)
    assert put.status_code == 200, put.text


async def engine_acts(api: ApiClient, session_id: str) -> list[str]:
    """Each act the fake engine recorded in the session's workspace, in order."""
    return (await session_file(api, session_id, ENGINE_ACTS_FILE)).decode().split()


async def attach_acknowledged(api: ApiClient, session_id: str) -> dict[str, Any]:
    """What the latest ``kind.attach`` of the session acknowledged, once the fake kind wrote it to its workspace."""

    async def written() -> dict[str, Any] | None:
        read = await api.request_raw("GET", f"/api/sessions/{session_id}/files/{ATTACHED_FILE}")
        return read.json() if read.status_code == 200 else None

    return await wait_for_async(written, deadline=TAKE_OVER_DEADLINE, message=f"session {session_id} never attached")


async def left_the_inbox(api: ApiClient, ask_id: str, *, deadline: float = SESSION_DEADLINE) -> None:
    """Wait up to ``deadline`` seconds for the ask ``ask_id`` to leave the pending list: the machinery closed it."""

    async def gone() -> bool:
        return ask_id not in await pending_ids(api)

    await wait_for_async(gone, deadline=deadline, message=f"ask {ask_id} never left the pending list")


def api_route_body(target_kind: str, target_name: str, runs_as: str) -> dict[str, Any]:
    """A poll-only api conversation route to ``target_name``, its turn run as the key ``runs_as``."""
    return {
        "door": "api:conversations-messages",
        "target_kind": target_kind,
        "target_name": target_name,
        "runs_as": runs_as,
    }


async def api_route(api: ApiClient, name: str, target_kind: str, target_name: str, runs_as: str, **fields: Any) -> Any:
    """Write the caller's poll-only api route ``name`` (:func:`api_route_body`), with the route's other ``fields``;
    the write's answer."""
    body = {**api_route_body(target_kind, target_name, runs_as), **fields}
    return await api.post(f"/api/conversations/{name}", json=body)


async def route_message(
    api: ApiClient, route: str, user: str, text: str, *, wait_seconds: float, **more: Any
) -> dict[str, Any]:
    """Post ``text`` from ``user`` on ``route``, its answer waited for up to ``wait_seconds`` within the call.

    With no wait the door defers the answer (``202``); with one the turn must answer within it (``200``)."""
    body = {"external_user_id": user, "text": text, "wait_seconds": wait_seconds, **more}
    expect = 202 if wait_seconds == 0 else 200
    return await api.post(f"/api/conversations/{route}/messages", json=body, expect=expect)


def opened_by(row: dict[str, Any], kind: str, name: str) -> bool:
    """Whether the session ``row``'s ``origin`` names the ``kind`` record ``name`` as the one whose fire opened it."""
    return (row.get("origin") or {}).get("record") == {"kind": kind, "name": name}


async def record_opened_rows(api: ApiClient, kind: str, name: str, count: int = 1) -> list[dict[str, Any]]:
    """The listed rows of the caller's sessions the ``kind`` record ``name`` opened, once ``count`` are listed."""

    async def listed() -> list[dict[str, Any]] | None:
        rows = [row for row in (await api.get("/api/sessions"))["items"] if opened_by(row, kind, name)]
        return rows if len(rows) >= count else None

    return await wait_for_async(
        listed, deadline=SESSION_DEADLINE, message=f"{kind} {name} never opened {count} session(s)"
    )


async def route_opened_row(api: ApiClient, route: str) -> dict[str, Any]:
    """The listed row of the one session of the caller's that ``route`` opened, once it is listed."""
    (row,) = await record_opened_rows(api, "route", route)
    return row


async def route_opened_session(api: ApiClient, route: str) -> str:
    """The id of the one session of the caller's that ``route`` opened, once it is listed."""
    return str((await route_opened_row(api, route))["id"])


async def route_outcome(api: ApiClient, route: str, message_id: str) -> dict[str, Any]:
    """The record of the message ``message_id`` on ``route``, once its turn has an outcome: a session took it, say."""

    async def outcome() -> dict[str, Any] | None:
        record = await api.get(f"/api/conversations/{route}/messages/{message_id}")
        return record if record["answer_status"] is not None else None

    return await wait_for_async(outcome, deadline=SESSION_DEADLINE, message=f"{message_id} never had an outcome")


async def route_reply(api: ApiClient, route: str, reply_id: str) -> dict[str, Any]:
    """The session's reply ``reply_id`` on ``route``, once its record is written."""

    async def written() -> dict[str, Any] | None:
        response = await api.request_raw("GET", f"/api/conversations/{route}/messages/{reply_id}")
        return response.json()["data"] if response.status_code == 200 else None

    return await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"no reply {reply_id} on route {route}")


async def send_abandoned(sending: asyncio.Future[Any]) -> None:
    """Let go of a send its worker's end leaves unanswered."""
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


async def close(api: ApiClient, session_id: str) -> None:
    """Close the session, forced."""
    await api.post(f"/api/sessions/{session_id}/close", json={"force": True})


def _stored(stack: TaiStack, query: LiteralString, session_id: str, *more: str) -> list[tuple[Any, ...]]:
    """The rows ``query`` reads for the session, and the further parameters ``more``, from the stack's Postgres."""
    res = stack.resources
    with (
        connect_stack_postgres(res) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(query, (session_id, *more))
        return cur.fetchall()


def written_commands(stack: TaiStack, session_id: str) -> list[str]:
    """The kind of every command written for the session, in written order, read from the stack's Postgres."""
    rows = _stored(stack, "SELECT kind FROM session_commands WHERE session_id = %s ORDER BY id", session_id)
    return [str(kind) for (kind,) in rows]


async def wakes_written(stack: TaiStack, session_id: str, count: int = 1) -> None:
    """Return once ``count`` ``wake`` commands were written for the session."""

    async def written() -> bool:
        return written_commands(stack, session_id).count("wake") >= count

    await wait_for_async(
        written, deadline=SESSION_DEADLINE, message=f"session {session_id} never had {count} wake written"
    )


def pending_commands(stack: TaiStack, session_id: str) -> list[tuple[str, dict[str, Any]]]:
    """The kind and payload of each command of the session not done yet, in written order, from the stack's Postgres."""
    query = "SELECT kind, payload FROM session_commands WHERE session_id = %s AND done_at IS NULL ORDER BY id"
    return [(str(kind), dict(payload)) for (kind, payload) in _stored(stack, query, session_id)]


def stored_events(stack: TaiStack, session_id: str) -> list[str]:
    """The name of each event of the session's log of record, in order, read from the stack's Postgres: readable while
    no worker serves."""
    rows = _stored(stack, "SELECT event FROM session_events WHERE session_id = %s ORDER BY seq", session_id)
    return [str(name) for (name,) in rows]


def stored_events_named(stack: TaiStack, session_id: str, name: str) -> list[dict[str, Any]]:
    """The data of each event ``name`` of the session's log of record, in order, read from the stack's Postgres:
    readable once its owner reads nothing."""
    query = "SELECT data FROM session_events WHERE session_id = %s AND event = %s ORDER BY seq"
    return [dict(data) for (data,) in _stored(stack, query, session_id, name)]


def stored_writes(stack: TaiStack, session_id: str) -> list[list[str]]:
    """The names of the session's events of record grouped by the write that logged them (one transaction time
    each), in order, read from the stack's Postgres."""
    rows = _stored(stack, "SELECT at, event FROM session_events WHERE session_id = %s ORDER BY seq", session_id)
    writes: list[list[str]] = []
    last_at: Any = None
    for at, name in rows:
        if not writes or at != last_at:
            writes.append([])
            last_at = at
        writes[-1].append(str(name))
    return writes


async def stored_expiry(stack: TaiStack, session_id: str) -> dict[str, Any]:
    """The data of the session's ``session.expired`` of record once it is written, its state ``expired`` then."""

    async def expired() -> list[dict[str, Any]] | None:
        return stored_events_named(stack, session_id, "session.expired") or None

    (data,) = await wait_for_async(expired, deadline=SESSION_DEADLINE, message=f"session {session_id} never expired")
    assert stored_state(stack, session_id) == "expired"
    return data


def stored_state(stack: TaiStack, session_id: str) -> str:
    """The session's state as the stack's Postgres holds it; the session's row is there."""
    [(stored,)] = _stored(stack, "SELECT state FROM sessions WHERE id = %s", session_id)
    return str(stored)


async def sandbox_probe(stack: TaiStack, op: str, **arguments: Any) -> dict[str, Any]:
    """One op of the e2e sandbox probe, as the deployment's root."""
    async with stack.mcp(auth=stack.auth_token) as mcp:
        return await sandbox_probe_on(mcp, op, **arguments)


async def sandbox_probe_on(mcp: McpClient, op: str, **arguments: Any) -> dict[str, Any]:
    """One op of the e2e sandbox probe in an open session of ``mcp``, raising loudly on a tool error (the outcome dict
    on success)."""
    result = await mcp.call_tool("e2e_sandbox_probe", {"op": op, **arguments})
    return result.data


async def reap_until(mcp: McpClient, session_id: str) -> None:
    """Drive the sandbox probe's reap in a session of ``mcp`` until it reaps ``session_id``."""

    async def reaped() -> bool:
        return session_id in (await sandbox_probe_on(mcp, "reap"))["reaped"]

    await wait_for_async(reaped, deadline=10.0, message=f"the short-TTL session {session_id} was never reaped")


def holding_process(stack: TaiStack) -> str:
    """The process serving ``stack.port_a``, the port ``person`` sends through: a sender takes the hold of a session
    none holds, so it holds every session the sets open there."""
    serving = [name for name in stack.specs if stack.port_a in stack.ports_for(name)]
    if len(serving) != 1:
        raise RuntimeError(f"the {stack.config.name!r} stack has no one process serving port {stack.port_a}: {serving}")
    return serving[0]


def lose_the_holder(stack: TaiStack) -> None:
    """Kill the worker holding the session outright, then respawn it."""
    holder = holding_process(stack)
    stack.kill(holder)
    stack.restart(holder)


def worker_log_size(stack: TaiStack) -> int:
    """The size of the holding worker's log now: where what it writes from here begins."""
    path = stack.process(holding_process(stack)).log_path
    return path.stat().st_size if path.exists() else 0


def worker_log_since(stack: TaiStack, offset: int) -> str:
    """What the holding worker wrote to its log from ``offset`` on."""
    with stack.process(holding_process(stack)).log_path.open("rb") as log:
        log.seek(offset)
        return log.read().decode("utf-8", errors="replace")


def begin_the_worker_s_stop(stack: TaiStack) -> asyncio.Future[None]:
    """Stop the worker holding the session as its process manager does, a SIGTERM; the stop, done once it exited."""
    handle = stack.process(holding_process(stack))
    return asyncio.ensure_future(asyncio.to_thread(handle.terminate, sigterm_grace=STOP_GRACE))


async def wait_for_the_app_s_stop(stack: TaiStack, offset: int) -> None:
    """Return once the holding worker's app began its stop: ``APP_STOP_LINE`` in its log from ``offset`` on."""

    async def stopping() -> bool:
        return APP_STOP_LINE in worker_log_since(stack, offset)

    await wait_for_async(stopping, deadline=STOP_GRACE, message="the worker's app never began its stop")


def respawn_the_worker(stack: TaiStack) -> None:
    """Start the holding worker again once it ended."""
    stack.restart(holding_process(stack))


def respawn_after_the_engine_ended_it(stack: TaiStack) -> None:
    """Wait for the holding worker the fake kind ended, then respawn it."""
    holder = holding_process(stack)
    handle = stack.procs[holder]
    wait_for(lambda: not handle.is_running() or None, deadline=60.0, message="the fake kind never ended its worker")
    stack.restart(holder)


__all__ = [
    "ACCOUNT_PASSWORD",
    "APP_STOP_LINE",
    "INPUT_CALLS",
    "REPORT_CREDENTIALS",
    "SESSION_DEADLINE",
    "STOP_GRACE",
    "TAKE_OVER_DEADLINE",
    "WORKSPACE_ROOT",
    "account",
    "api_route",
    "api_route_body",
    "attach_acknowledged",
    "begin_the_worker_s_stop",
    "calling_session",
    "close",
    "credentials_handed",
    "engine_acts",
    "engine_turn_final",
    "engine_turn_refused",
    "engine_turns",
    "event",
    "event_after_close",
    "event_names",
    "events",
    "events_named",
    "file_put",
    "final_text",
    "frames",
    "holding_process",
    "input_ids",
    "input_reply",
    "input_turn",
    "listed_row",
    "logged_until",
    "lose_the_holder",
    "media_upload",
    "opened",
    "opened_by",
    "pending_commands",
    "person",
    "person_key",
    "record_opened_rows",
    "respawn_after_the_engine_ended_it",
    "respawn_the_worker",
    "route_message",
    "route_opened_row",
    "route_opened_session",
    "route_outcome",
    "route_reply",
    "sandbox_probe",
    "send_abandoned",
    "session_compute",
    "session_file",
    "state",
    "stored_events",
    "stored_events_named",
    "stored_expiry",
    "stored_state",
    "stored_writes",
    "switch_image",
    "template",
    "turn_reply",
    "turn_row",
    "turn_row_connections",
    "turn_tool_call",
    "uploaded_media",
    "wait_for_the_app_s_stop",
    "wakes_written",
    "worker_log_since",
    "worker_log_size",
    "written_commands",
]
