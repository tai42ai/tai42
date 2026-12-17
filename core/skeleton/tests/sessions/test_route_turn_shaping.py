"""An input turn's shaping by the route that delivered it: the media its input adds, admitted as the input act.

A media the route's turn built into the input that the written input did not carry is admitted where it is the pending
file of the principal the turn acts as — its identity's, else the session's owner — and refused as the input act
refuses it otherwise; the shaping binds none, and the turn binds it once its ``turn.started`` holds the shaped input. A
start program that builds no input marks the shaping so, and the input is dropped with no turn.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.sessions import SessionInput

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions import media_binding, route_turn
from tai42_skeleton.sessions.actor.route_turns import shape_turn_input
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.route_turn import RouteTurnOpening


class _AddingRoute:
    """The route's side of the turn: its start program adds ``added`` to the input, or builds none."""

    def __init__(self, added: Sequence[str], *, builds_none: bool = False) -> None:
        self.added = list(added)
        self.builds_none = builds_none

    async def open(self, opening: RouteTurnOpening) -> object | None:
        if self.builds_none:
            return None
        await opening.admit_input(SessionInput(text="hi", attachments=self.added), ())
        return SimpleNamespace(input=ShapedInput(text="hi", attachments=self.added), binding=None)


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The input act's media taken for the input: ``own-1`` alice's pending file, ``gone-1`` one it does not hold."""
    calls: list[tuple[str, str]] = []
    metas = {"own-1": SimpleNamespace(media_id="own-1", pending=True, owner_principal="alice", kind=None)}

    async def get(media_id: str) -> object | None:
        return metas.get(media_id)

    async def claim(media_id: str, *, kind: str, record_id: str, principal: str) -> bool:
        return True

    async def settle(media_id: str, *, kind: str, record_id: str) -> None:
        calls.append((media_id, record_id))

    monkeypatch.setattr(media_binding, "kind_reads_images", lambda name: False)
    monkeypatch.setattr(
        media_binding, "get_conversations_manager", lambda: SimpleNamespace(media_meta=SimpleNamespace(get=get))
    )
    monkeypatch.setattr(media_binding, "claim_media", claim)
    monkeypatch.setattr(media_binding, "settle_media_claim", settle)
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


async def test_the_owner_s_own_file_the_input_adds_is_admitted_and_bound_once_its_turn_starts(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["own-1"]))
    held = _held()

    shaping = await shape_turn_input(held, _row(), _ALICE)

    assert (shaping.failure, shaping.no_input, bound) == (None, False, [])
    await shaping.bind_added_media(held.record)
    assert bound == [("own-1", "i-1")]


async def test_the_input_act_refuses_a_media_the_platform_does_not_hold(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["gone-1"]))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert isinstance(shaping.failure, BadRequestError)
    assert str(shaping.failure) == "media gone-1 is unknown, expired or not yours"
    assert bound == []


async def test_a_turn_whose_identity_has_no_principal_binds_the_session_owner_s_file(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["own-1"]))
    held = _held()

    shaping = await shape_turn_input(held, _row(), CallerIdentity(user_id="alice"))
    await shaping.bind_added_media(held.record)

    assert (shaping.failure, shaping.principal) == (None, "alice")
    assert bound == [("own-1", "i-1")]


async def test_a_start_program_that_builds_no_input_marks_the_shaping(
    monkeypatch: pytest.MonkeyPatch, bound: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute([], builds_none=True))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert (shaping.no_input, shaping.opened, shaping.failure) == (True, None, None)


class _CancelledRoute:
    """The route's side of the turn, its holder's task cancelled once its start program's media were admitted."""

    async def open(self, opening: RouteTurnOpening) -> object | None:
        await opening.admit_input(SessionInput(text="hi", attachments=["own-1"]), ())
        raise asyncio.CancelledError


async def test_a_cancel_during_the_shaping_binds_nothing_and_the_next_execution_shapes_the_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    meta = SimpleNamespace(media_id="own-1", pending=True, owner_principal="alice", kind=None, bound_record_id=None)

    async def get(media_id: str) -> object | None:
        return meta if media_id == "own-1" else None

    async def claim(media_id: str, *, kind: str, record_id: str, principal: str) -> bool:
        meta.pending, meta.bound_record_id = False, record_id
        return True

    monkeypatch.setattr(media_binding, "kind_reads_images", lambda name: False)
    monkeypatch.setattr(
        media_binding, "get_conversations_manager", lambda: SimpleNamespace(media_meta=SimpleNamespace(get=get))
    )
    monkeypatch.setattr(media_binding, "claim_media", claim)
    monkeypatch.setattr(route_turn, "_hooks", _CancelledRoute())

    with pytest.raises(asyncio.CancelledError):
        await shape_turn_input(_held(), _row(), _ALICE)
    assert (meta.pending, meta.bound_record_id) == (True, None)

    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["own-1"]))
    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert shaping.failure is None
