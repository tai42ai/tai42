"""The input seam's refusals before any write: no door context, a door the registry does not hold, an empty input."""

from __future__ import annotations

import pytest
from tai42_contract.doors import MissingDoorContextError
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateContext

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import input_seam
from tai42_skeleton.operations.sessions.input_seam import InputDoorNotHeldError, deliver_input
from tai42_skeleton.states.context import state_context

from ..conversations.fetched_media import media_door, stored_ask_image, uploads_of
from .conftest import SESSIONS_DOOR

_ID = "0b9e4c7e-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _no_session_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(session_id: str, *, delivering: bool = False) -> None:
        raise AssertionError("the seam read the session before its door refusal")

    monkeypatch.setattr(input_seam, "reached_session", _never)


async def test_an_input_under_no_door_context_is_an_internal_error_of_the_bypass_class() -> None:
    with pytest.raises(MissingDoorContextError):
        await deliver_input(_ID, SessionInput(text="hi"))


async def test_an_input_through_a_door_the_registry_does_not_hold_is_refused_in_the_route_form() -> None:
    with (
        state_context(StateContext(door="api:nowhere", candidates=None, thread=None)),
        pytest.raises(InputDoorNotHeldError) as raised,
    ):
        await deliver_input(_ID, SessionInput(text="hi"))
    assert raised.value.status == 500
    assert str(raised.value) == "input through door api:nowhere, which the registry does not hold"


@pytest.mark.parametrize("body", [SessionInput(), SessionInput(text="")], ids=["no text", "an empty text"])
async def test_an_empty_input_is_refused(monkeypatch: pytest.MonkeyPatch, body: SessionInput) -> None:
    monkeypatch.setattr(input_seam, "lookup_door", lambda name: None)
    with (
        state_context(SESSIONS_DOOR),
        pytest.raises(BadRequestError, match=r"^empty input$"),
    ):
        await deliver_input(_ID, body)


@pytest.fixture
def media_world(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """An input seam whose attachments ``m1`` and ``m3`` the claim takes and ``m2`` it refuses."""
    from types import SimpleNamespace

    from tai42_skeleton.interactions import record_media_claims
    from tai42_skeleton.interactions.media_claims import MediaClaimed, media_refusal
    from tai42_skeleton.sessions import input_media

    calls: list[tuple[str, str, str]] = []

    async def reached(session_id: str, *, delivering: bool = False) -> object:
        return SimpleNamespace(id=session_id, kind="scripted")

    async def claim(media_id: str, *, kind: str, record_id: str, principal: str) -> MediaClaimed:
        calls.append(("claim", media_id, record_id))
        if media_id == "m2":
            raise media_refusal(media_id)
        return MediaClaimed.MADE

    async def drop(media_id: str, *, kind: str, record_id: str) -> None:
        calls.append(("drop", media_id, record_id))

    async def settle(media_id: str, *, kind: str, record_id: str) -> None:
        calls.append(("settle", media_id, record_id))

    monkeypatch.setattr(input_seam, "lookup_door", lambda name: None)
    monkeypatch.setattr(input_seam, "reached_session", reached)
    monkeypatch.setattr(input_seam, "ended_detail", lambda record, now: None)
    monkeypatch.setattr(input_seam, "caller", lambda: "alice")
    monkeypatch.setattr(input_media, "kind_reads_images", lambda name: True)
    monkeypatch.setattr(record_media_claims, "claim_media", claim)
    monkeypatch.setattr(record_media_claims, "drop_media_claim", drop)
    monkeypatch.setattr(record_media_claims, "settle_media_claim", settle)
    return calls


async def test_an_input_whose_later_attachment_is_refused_drops_the_earlier_claim_and_is_never_written(
    media_world: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never_written(*args: object) -> object:
        raise AssertionError("the input was written past its attachment's refusal")

    monkeypatch.setattr(input_seam, "_write_input", never_written)
    with (
        state_context(SESSIONS_DOOR),
        pytest.raises(BadRequestError, match=r"^media m2 is unknown, expired or not yours$"),
    ):
        await deliver_input(_ID, SessionInput(text="hi", attachments=["m1", "m2"]))
    (input_id,) = {input_id for _, _, input_id in media_world}
    assert media_world == [
        ("claim", "m1", input_id),
        ("claim", "m2", input_id),
        ("drop", "m1", input_id),
    ]


async def test_an_input_whose_write_fails_after_every_claim_drops_every_one_and_settles_none(
    media_world: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def write_fails(*args: object, **shaping: object) -> object:
        raise ConnectionError("the database is gone")

    monkeypatch.setattr(input_seam, "_write_input", write_fails)
    with (
        state_context(SESSIONS_DOOR),
        pytest.raises(ConnectionError, match=r"^the database is gone$"),
    ):
        await deliver_input(_ID, SessionInput(text="hi", attachments=["m1", "m3"]))
    (input_id,) = {input_id for _, _, input_id in media_world}
    assert media_world == [
        ("claim", "m1", input_id),
        ("claim", "m3", input_id),
        ("drop", "m1", input_id),
        ("drop", "m3", input_id),
    ]


@pytest.mark.parametrize("reads_images", [True, False], ids=["a kind reading images", "a kind reading none"])
async def test_an_input_naming_an_ask_s_stored_image_is_written_with_it_where_its_kind_reads_images(
    media_world: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx, reads_images
) -> None:
    from tai42_skeleton.interactions import record_media_claims
    from tai42_skeleton.interactions.media_claims import claim_media
    from tai42_skeleton.sessions import input_media

    written: list[list[str]] = []

    async def write(session_id: str, input_id: str, body: SessionInput, *args: object, **shaping: object) -> object:
        written.append(body.attachments)
        return 1, {}, None

    async def started(*args: object) -> int:
        return 1

    monkeypatch.setattr(input_seam, "_write_input", write)
    monkeypatch.setattr(input_seam, "_turn_started_here", started)
    monkeypatch.setattr(record_media_claims, "claim_media", claim_media)
    monkeypatch.setattr(input_media, "kind_reads_images", lambda name: reads_images)
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    async with uploads_of(monkeypatch, media_door(monkeypatch)):
        with state_context(SESSIONS_DOOR):
            if reads_images:
                await deliver_input(_ID, SessionInput(text="hi", attachments=[stored]))
            else:
                with pytest.raises(BadRequestError, match=r"^kind scripted accepts no images$"):
                    await deliver_input(_ID, SessionInput(text="hi", attachments=[stored]))
    assert written == ([[stored]] if reads_images else [])
    assert media_world == []
