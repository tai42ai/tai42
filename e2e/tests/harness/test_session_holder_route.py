"""Harness self-test: the session-holder route answers the token of the hold its own worker has, and none beside it."""

from __future__ import annotations

import asyncio
import importlib
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import httpx
import pytest
from fastmcp import FastMCP
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door
from tai42_skeleton.app.http import HttpSurface
from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR
from tai42_skeleton.sessions.actor.running_holders import serve

from tai42_e2e.manifests.sessions import SESSION_HOLDER_MODULE
from tai42_e2e_fixtures.session_holder_names import SESSION_HOLDER_PATH

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

pytestmark = pytest.mark.needs("no-stack")


@dataclass
class _ServingApp:
    """The app a route registers on, as the registration reads it: the server it serves through."""

    _fast_mcp: FastMCP


async def test_a_worker_answers_the_token_of_its_own_hold_and_none_once_it_ended() -> None:
    server = FastMCP("session-holder")
    register_door(API_SESSIONS_DOOR)
    with tai42_app.bound(SimpleNamespace(http=HttpSurface(_ServingApp(server)))):
        importlib.import_module(SESSION_HOLDER_MODULE)
    released = asyncio.Event()
    held = SimpleNamespace(session_id="held-here", token="the-hold")
    serve(cast("Holder", SimpleNamespace(held=held, run=released.wait)))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(server.http_app()), base_url="http://worker") as client:

        async def token(session_id: str) -> str | None:
            answer = await client.get(SESSION_HOLDER_PATH.format(session_id=session_id))
            assert answer.status_code == 200, answer.text
            return answer.json()["data"]["token"]

        assert await token("held-here") == "the-hold"
        assert await token("held-elsewhere") is None
        released.set()
        await asyncio.wait([task for task in asyncio.all_tasks() if task.get_name() == "tai-session-holder-held-here"])
        assert await token("held-here") is None
