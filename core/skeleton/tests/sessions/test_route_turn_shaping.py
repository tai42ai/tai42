"""An input turn's shaping by the route that delivered it: the media its start program adds, admitted as the input act.

A media the route's start program built that the written input did not carry is bound to the input where it is the
pending file of the principal the turn acts as — its identity's, else the session's owner — and refused as the input
act refuses it otherwise: the program's failure, which returns what the opening bound to pending. A start program that
builds no input marks the shaping so, and the input is dropped with no turn.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.sessions import media_binding, route_turn
from tai42_skeleton.sessions.actor import route_turns
from tai42_skeleton.sessions.actor.route_turns import shape_turn_input
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.route_turn import RouteTurnOpening, StartProgramError


class _AddingRoute:
    """The route's side of the turn: its start program adds ``added`` to the input, or builds none."""

    def __init__(self, added: Sequence[str], *, builds_none: bool = False) -> None:
        self.added = list(added)
        self.builds_none = builds_none

    async def open(self, opening: RouteTurnOpening) -> object | None:
        if self.builds_none:
            return None
        await opening.admit_media(self.added)
        return SimpleNamespace(input=None, binding=None)


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The input act's media binds: ``own-1`` alice's pending file, ``gone-1`` a media the platform does not hold."""
    calls: list[tuple[str, str]] = []
    metas = {"own-1": SimpleNamespace(media_id="own-1", pending=True, owner_principal="alice", kind=None)}

    async def get(media_id: str) -> object | None:
        return metas.get(media_id)

    async def bind(media_id: str, *, principal: str, input_id: str) -> object:
        calls.append((media_id, input_id))
        return metas[media_id]

    monkeypatch.setattr(media_binding, "kind_reads_images", lambda name: False)
    monkeypatch.setattr(
        media_binding, "get_conversations_manager", lambda: SimpleNamespace(media_meta=SimpleNamespace(get=get))
    )
    monkeypatch.setattr(media_binding, "bind_media_to_input", bind)
    return calls


@pytest.fixture
def unbound(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """Each return of an input's media to pending, ``(input_id, media_ids)``."""
    calls: list[tuple[str, list[str]]] = []

    async def unbind(input_id: str, media_ids: Sequence[str]) -> None:
        calls.append((input_id, list(media_ids)))

    monkeypatch.setattr(route_turns, "unbind_input_media", unbind)
    return calls


# The identity the turn acts as: alice's.
_ALICE = CallerIdentity(user_id="alice", principal="alice")


def _held() -> Any:
    return SimpleNamespace(session_id="s-1", record=SimpleNamespace(kind="scripted", owner="alice"))


def _row() -> InputRecord:
    return InputRecord(
        input_id="i-1",
        session_id="s-1",
        received_at=datetime.now(UTC),
        text="hi",
        attachments=[],
        door="channel:line",
        key=None,
        reply_to={"route": "line", "address": "alice", "message_id": "m-1"},
        turn=None,
    )


async def test_the_owner_s_own_file_the_start_program_adds_is_bound_to_the_input(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["own-1"]))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert (shaping.failure, shaping.no_input, shaping.admitted) == (None, False, ("own-1",))
    assert bound == [("own-1", "i-1")]


async def test_a_media_the_platform_does_not_hold_fails_the_start_program(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]], unbound: list[tuple[str, list[str]]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["gone-1"]))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert isinstance(shaping.failure, StartProgramError)
    assert str(shaping.failure) == (
        "start_expr built an input the session does not take: media gone-1 is unknown, expired or not yours"
    )
    assert bound == []
    assert unbound == [("i-1", ["gone-1"])]
    assert shaping.admitted == ()


async def test_a_turn_whose_identity_has_no_principal_binds_the_session_owner_s_file(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["own-1"]))

    shaping = await shape_turn_input(_held(), _row(), CallerIdentity(user_id="alice"))

    assert shaping.failure is None
    assert bound == [("own-1", "i-1")]


async def test_a_start_program_that_builds_no_input_marks_the_shaping(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute([], builds_none=True))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert (shaping.no_input, shaping.opened, shaping.failure) == (True, None, None)
