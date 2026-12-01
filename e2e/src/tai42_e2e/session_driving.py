"""What the e2e sets drive a session with: a person's client, a template of the fake kind, the log's reads, the
commands written for it as the stack's store holds them, the loss of the worker holding a session, and the sandbox
probe's acts on its compute."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import psycopg

from tai42_e2e.accounts_flow import invite_accept_login
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import seed_editor_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for, wait_for_async
from tai42_e2e_kinds.names import FAKE_KIND

#: How long a session's act is waited for on its log.
SESSION_DEADLINE = 30.0

#: The one worker of a sessions stack, whose loss loses the holder of every session.
WORKER = "serve"

#: The replica of a replicas stack serving its first port, ``TaiStack.port_a``.
FIRST_REPLICA = "serve-a"

#: How long a take-over is waited for: the respawn, the lease's lapse and a walk.
TAKE_OVER_DEADLINE = 90.0

#: The password an account the sets sign in sets and signs in with.
ACCOUNT_PASSWORD = "session-owner-password-1"


def person(stack: TaiStack, uniq: Callable[[str], str]) -> ApiClient:
    """An editor-role account acting through a seeded key of its own."""
    owner = uniq("session-owner").replace("_", "-")
    key = seed_editor_principal(stack.infra, stack.resources, owner_id=owner, key_id=f"{owner}-key")
    return key.api(stack.base_url())


async def account(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[str, ApiClient]:
    """An editor-role account signed in, acting through its own login: its user id and its client."""
    root = stack.api()
    email = f"{uniq('session-owner')}@e2e.test"
    user_id, token = await invite_accept_login(
        root, ApiClient(stack.base_url()), email=email, role="editor", password=ACCOUNT_PASSWORD
    )
    return user_id, root.with_token(token)


async def template(api: ApiClient, uniq: Callable[[str], str], **fields: Any) -> str:
    """A template of the fake kind, its script in ``kind_settings``; its name."""
    name = uniq("assistant").replace("_", "-")
    body = {"name": name, "kind": FAKE_KIND, "instructions": "Answer in one line.", **fields}
    await api.post("/api/agents", json=body)
    return name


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


def frames(body: str) -> list[dict[str, Any]]:
    """The frames of an attach's body."""
    return [json.loads(line[len("data: ") :]) for line in body.splitlines() if line.startswith("data: ")]


async def events(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The session's log as its owner's attach replays it, read until the stream goes idle or ends."""
    return frames(await api.sse_until_idle(f"/api/sessions/{session_id}/events"))


async def event(
    api: ApiClient, session_id: str, name: str, *, count: int = 1, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The ``count``-th event ``name`` of the session's log, waited for up to ``deadline`` seconds."""

    async def logged() -> dict[str, Any] | None:
        named = [frame for frame in await events(api, session_id) if frame["event"] == name]
        return named[count - 1] if len(named) >= count else None

    return await wait_for_async(logged, deadline=deadline, message=f"session {session_id} never logged {name}")


async def state(api: ApiClient, session_id: str, wanted: str, *, deadline: float = SESSION_DEADLINE) -> dict[str, Any]:
    """The session's detail once it reads ``wanted``, waited for up to ``deadline`` seconds."""

    async def reached() -> dict[str, Any] | None:
        detail = await api.get(f"/api/sessions/{session_id}")
        return detail if detail["state"] == wanted else None

    return await wait_for_async(reached, deadline=deadline, message=f"session {session_id} never reached {wanted}")


async def final_text(api: ApiClient, session_id: str, turn: int) -> str:
    """The text of turn ``turn``'s ``message.final``."""
    finals = [frame for frame in await events(api, session_id) if frame["event"] == "message.final"]
    (final,) = [frame for frame in finals if frame["turn"] == turn]
    return str(final["data"]["text"])


async def close(api: ApiClient, session_id: str) -> None:
    """Close the session, forced."""
    await api.post(f"/api/sessions/{session_id}/close", json={"force": True})


def written_commands(stack: TaiStack, session_id: str) -> list[str]:
    """The kind of every command written for the session, in written order, read from the stack's Postgres."""
    res = stack.resources
    with (
        psycopg.connect(
            host=res.pg_host, port=res.pg_port, user=res.pg_user, password=res.pg_password, dbname=res.pg_db
        ) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("SELECT kind FROM session_commands WHERE session_id = %s ORDER BY id", (session_id,))
        return [str(kind) for (kind,) in cur.fetchall()]


async def sandbox_probe(stack: TaiStack, op: str, **arguments: Any) -> dict[str, Any]:
    """One op of the e2e sandbox probe, as the deployment's root."""
    async with stack.mcp(auth=stack.auth_token) as mcp:
        result = await mcp.call_tool("e2e_sandbox_probe", {"op": op, **arguments})
    return result.data


def lose_the_holder(stack: TaiStack) -> None:
    """Kill the worker holding every session outright, then respawn it."""
    stack.kill(WORKER)
    stack.restart(WORKER)


def respawn_after_the_engine_ended_it(stack: TaiStack) -> None:
    """Wait for the worker the fake kind ended, then respawn it."""
    handle = stack.procs[WORKER]
    wait_for(lambda: not handle.is_running() or None, deadline=60.0, message="the fake kind never ended its worker")
    stack.restart(WORKER)


__all__ = [
    "ACCOUNT_PASSWORD",
    "FIRST_REPLICA",
    "SESSION_DEADLINE",
    "TAKE_OVER_DEADLINE",
    "WORKER",
    "account",
    "close",
    "event",
    "events",
    "final_text",
    "frames",
    "lose_the_holder",
    "media_upload",
    "opened",
    "person",
    "respawn_after_the_engine_ended_it",
    "sandbox_probe",
    "state",
    "template",
    "written_commands",
]
