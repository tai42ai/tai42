"""What a set opens a session with: a person's client, a template of the fake kind and its scripts, an image the fake
provider's switch names, the session opened and closed, and the turn that reports the credentials it was handed."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from tai42_e2e.accounts_flow import invite_accept_login
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import SeededKey, seed_editor_principal
from tai42_e2e.session_log import event, final_text
from tai42_e2e.session_rows import state
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures import sandbox_switches
from tai42_e2e_kinds.names import FAKE_KIND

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


async def close(api: ApiClient, session_id: str) -> None:
    """Close the session, forced."""
    await api.post(f"/api/sessions/{session_id}/close", json={"force": True})


async def credentials_handed(api: ApiClient, agent: str) -> tuple[str, dict[str, str | None]]:
    """A session of ``agent`` (scripted ``REPORT_CREDENTIALS``) run for one turn: its id and the credentials the turn
    reported."""
    session_id = await opened(api, agent)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "credentials"})
    await state(api, session_id, "idle")
    return session_id, json.loads(await final_text(api, session_id, 1))


__all__ = [
    "ACCOUNT_PASSWORD",
    "INPUT_CALLS",
    "REPORT_CREDENTIALS",
    "account",
    "calling_session",
    "close",
    "credentials_handed",
    "opened",
    "person",
    "person_key",
    "switch_image",
    "template",
]
