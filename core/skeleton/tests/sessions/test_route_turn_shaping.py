"""An input turn's shaping by the route that delivered it: the media its input adds, admitted as a step's.

A media the route's turn built into the input that the written input did not carry is admitted where the platform
holds it, and claimed by nothing; the pending upload of the principal the turn acts as — its identity's, else the
session's owner — is refused as a pending upload no record holds, and any other id as the input act refuses it. A
start program that builds no input marks the shaping so, and the input is dropped with no turn. One that builds an input
the store refuses fails the shaping as the start program's.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind
from tai42_kit.interactions.start_program import StartProgramError

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions import input_media, route_turn
from tai42_skeleton.sessions.actor.route_turns import shape_turn_input
from tai42_skeleton.sessions.input_shaping import ShapedInput, program_built_input
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.route_turn import RouteTurnOpening

from ..conversations.fetched_media import stored_ask_image


class _AddingRoute:
    """The route's side of the turn: its start program adds ``added`` to the input, or builds none."""

    def __init__(self, added: Sequence[str], *, builds_none: bool = False) -> None:
        self.added = list(added)
        self.builds_none = builds_none

    async def open(self, opening: RouteTurnOpening) -> object | None:
        if self.builds_none:
            return None
        await opening.admit_input(ShapedInput(text="hi", attachments=self.added), ())
        return SimpleNamespace(input=ShapedInput(text="hi", attachments=self.added), binding=None)


def _meta(media_id: str, **over: Any) -> InboundMediaMeta:
    fields: dict[str, Any] = {
        "media_id": media_id,
        "mime": "text/plain",
        "size": 5,
        "sha256": "0" * 64,
        "filename": "notes.txt",
        "kind": MediaKind.DOCUMENT,
        "storage_path": f"inbound-media/{media_id}",
        "pending": True,
        "owner_channel_id": "",
        "owner_participant_identity": "",
        "owner_principal": "alice",
    }
    return InboundMediaMeta(**(fields | over))


class _Media:
    """The media store a step's admission reads: ``own-1`` alice's pending upload, ``held-1`` a record's media.

    Every mutation it is asked for is recorded in ``changed``: a step claims nothing.
    """

    def __init__(self) -> None:
        self.metas = {
            "own-1": _meta("own-1"),
            "held-1": _meta("held-1", pending=False, owner_principal=None, bound_record_id="msg-1"),
        }
        self.changed: list[str] = []

    async def get(self, media_id: str) -> InboundMediaMeta | None:
        return self.metas.get(media_id)

    async def score(self, media_id: str) -> float:
        return time.time() + 3600

    def __getattr__(self, name: str) -> Any:
        async def changed(*args: Any, **kwargs: Any) -> int:
            self.changed.append(name)
            return 0

        return changed


@pytest.fixture
def media(monkeypatch: pytest.MonkeyPatch) -> _Media:
    store = _Media()
    monkeypatch.setattr(input_media, "kind_reads_images", lambda name: False)
    monkeypatch.setattr(media_claims, "get_conversations_manager", lambda: SimpleNamespace(media_meta=store))
    return store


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
        reply_to={"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"},
        turn=None,
    )


@pytest.mark.parametrize("reads_images", [True, False], ids=["a kind reading images", "a kind reading none"])
async def test_an_ask_s_stored_image_that_the_input_adds_is_admitted_where_the_kind_reads_images(
    monkeypatch: pytest.MonkeyPatch, media: _Media, fake_redis, fake_client_ctx, reads_images: bool
) -> None:
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute([stored]))
    monkeypatch.setattr(input_media, "kind_reads_images", lambda name: reads_images)

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    if reads_images:
        assert (shaping.failure, shaping.input.attachments) == (None, [stored])
    else:
        assert str(shaping.failure) == "kind scripted accepts no images"
    assert media.changed == []


async def test_a_media_a_record_holds_that_the_input_adds_is_admitted_and_claimed_by_nothing(
    monkeypatch: pytest.MonkeyPatch, media: _Media
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["held-1"]))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert (shaping.failure, shaping.no_input) == (None, False)
    assert shaping.input.attachments == ["held-1"]
    assert media.changed == []


@pytest.mark.parametrize(
    "identity", [_ALICE, CallerIdentity(user_id="alice")], ids=["the identity's", "the session owner's"]
)
async def test_the_principal_s_own_pending_upload_the_input_adds_is_refused_and_left_as_it_was(
    monkeypatch: pytest.MonkeyPatch, media: _Media, identity: CallerIdentity
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["own-1"]))

    shaping = await shape_turn_input(_held(), _row(), identity)

    assert isinstance(shaping.failure, BadRequestError)
    assert str(shaping.failure).startswith("media own-1 is a pending upload no record holds: ")
    assert media.changed == []


async def test_the_input_act_refuses_a_media_the_platform_does_not_hold(
    monkeypatch: pytest.MonkeyPatch, media: _Media
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["gone-1"]))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert isinstance(shaping.failure, BadRequestError)
    assert str(shaping.failure) == "media gone-1 is unknown, expired or not yours"


async def test_a_start_program_that_builds_no_input_marks_the_shaping(
    monkeypatch: pytest.MonkeyPatch, media: _Media
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute([], builds_none=True))

    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert (shaping.no_input, shaping.opened, shaping.failure) == (True, None, None)


class _CancelledRoute:
    """The route's side of the turn, its holder's task cancelled once its start program's media were admitted."""

    async def open(self, opening: RouteTurnOpening) -> object | None:
        await opening.admit_input(ShapedInput(text="hi", attachments=["held-1"]), ())
        raise asyncio.CancelledError


async def test_a_cancel_during_the_shaping_changes_no_media_and_the_next_execution_shapes_the_input(
    monkeypatch: pytest.MonkeyPatch, media: _Media
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _CancelledRoute())

    with pytest.raises(asyncio.CancelledError):
        await shape_turn_input(_held(), _row(), _ALICE)
    assert media.changed == []

    monkeypatch.setattr(route_turn, "_hooks", _AddingRoute(["held-1"]))
    shaping = await shape_turn_input(_held(), _row(), _ALICE)

    assert (shaping.failure, shaping.input.attachments) == (None, ["held-1"])


class _BuildingRoute:
    """The route's side of the turn, its start program having built ``built``."""

    def __init__(self, built: object) -> None:
        self.built = built

    async def open(self, opening: RouteTurnOpening) -> object | None:
        return SimpleNamespace(input=program_built_input(self.built), binding=None)


@pytest.mark.parametrize(
    "built",
    [{"text": "a\x00b"}, {"text": "hi", "unseen": [{"role": "user", "content": "a\x00b"}]}],
    ids=["its text", "a line"],
)
async def test_an_input_built_with_a_character_the_store_refuses_fails_the_shaping_and_the_next_input_is_shaped(
    monkeypatch: pytest.MonkeyPatch, media: _Media, built: object
) -> None:
    monkeypatch.setattr(route_turn, "_hooks", _BuildingRoute(built))
    shaping = await shape_turn_input(_held(), _row(), _ALICE)
    assert isinstance(shaping.failure, StartProgramError)
    assert str(shaping.failure) == "start_expr built an input the store refuses: a NUL character is not stored"

    monkeypatch.setattr(route_turn, "_hooks", _BuildingRoute({"text": "ab"}))
    shaping = await shape_turn_input(_held(), _row(), _ALICE)
    assert (shaping.failure, shaping.input.text) == (None, "ab")
