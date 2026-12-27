"""A record's media: claimed around its write, dropped where it fails, settled once it is written, under its kind."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from tai42_skeleton.interactions import record_media_claims
from tai42_skeleton.interactions.media_claims import MediaClaimed, media_refusal
from tai42_skeleton.operations.errors import BadRequestError, NotSupportedError


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"held": set(), "refused": set(), "standing": set(), "outbound": set(), "calls": []}
    state["settle_fails"] = False
    state["drop_fails"] = {}
    state["no_claims_store"] = False

    async def outbound(media_ids: list[str]) -> frozenset[str]:
        return frozenset(state["outbound"].intersection(media_ids))

    async def claim(media_id: str, *, kind: str, record_id: str, principal: str) -> MediaClaimed:
        state["calls"].append(("claim", media_id, kind, record_id, principal))
        if state["no_claims_store"]:
            raise NotSupportedError("no conversations store")
        if media_id in state["refused"]:
            raise media_refusal(media_id)
        if media_id in state["held"]:
            return MediaClaimed.HELD
        return MediaClaimed.STANDING if media_id in state["standing"] else MediaClaimed.MADE

    async def drop(media_id: str, *, kind: str, record_id: str) -> None:
        state["calls"].append(("drop", media_id, kind, record_id))
        if media_id in state["drop_fails"]:
            raise state["drop_fails"][media_id]

    async def settle(media_id: str, *, kind: str, record_id: str) -> None:
        state["calls"].append(("settle", media_id, kind, record_id))
        if state["settle_fails"]:
            raise ConnectionError("the media store is gone")

    monkeypatch.setattr(record_media_claims, "outbound_media_ids", outbound)
    monkeypatch.setattr(record_media_claims, "claim_media", claim)
    monkeypatch.setattr(record_media_claims, "drop_media_claim", drop)
    monkeypatch.setattr(record_media_claims, "settle_media_claim", settle)
    return state


def _claimed(media_ids: list[str]) -> Any:
    return record_media_claims.claimed_record_media("schedule", "morning", media_ids, principal="alice")


async def test_each_media_is_claimed_under_the_record_s_kind_and_id_before_the_write_and_settled_after_it(
    world: dict[str, Any],
) -> None:
    world["held"].add("m2")
    async with _claimed(["m1", "m2"]):
        pass
    assert world["calls"] == [
        ("claim", "m1", "schedule", "morning", "alice"),
        ("claim", "m2", "schedule", "morning", "alice"),
        ("settle", "m1", "schedule", "morning"),
    ]


async def test_a_write_that_fails_drops_every_claim_it_made_and_settles_none(world: dict[str, Any]) -> None:
    with pytest.raises(ConnectionError, match=r"^the database is gone$"):
        async with _claimed(["m1", "m2"]):
            raise ConnectionError("the database is gone")
    assert [call[:2] for call in world["calls"]] == [("claim", "m1"), ("claim", "m2"), ("drop", "m1"), ("drop", "m2")]


async def test_a_media_no_claim_takes_refuses_the_write_dropping_the_claims_made(world: dict[str, Any]) -> None:
    world["refused"].add("m2")
    with pytest.raises(BadRequestError, match=r"^media m2 is unknown, expired or not yours$"):
        async with _claimed(["m1", "m2"]):
            pass
    assert [call[:2] for call in world["calls"]] == [("claim", "m1"), ("claim", "m2"), ("drop", "m1")]


async def test_a_media_the_outbound_store_holds_is_held_and_claimed_by_nothing(world: dict[str, Any]) -> None:
    world["refused"] |= {"m2", "m3"}
    world["outbound"].add("m2")
    async with _claimed(["m1", "m2"]):
        pass
    assert [call[:2] for call in world["calls"]] == [("claim", "m1"), ("claim", "m2"), ("settle", "m1")]

    with pytest.raises(BadRequestError, match=r"^media m3 is unknown, expired or not yours$"):
        async with _claimed(["m2", "m3"]):
            pass


async def test_with_no_conversations_store_a_media_the_outbound_store_holds_is_held_and_any_other_is_unsupported(
    world: dict[str, Any],
) -> None:
    world["no_claims_store"] = True
    world["outbound"].add("m1")
    async with _claimed(["m1"]):
        pass
    assert [call[0] for call in world["calls"]] == ["claim"]

    with pytest.raises(NotSupportedError, match=r"^no conversations store$"):
        async with _claimed(["m2"]):
            pass


async def test_a_claim_its_record_already_held_stands_where_the_write_fails_and_is_settled_where_it_is_written(
    world: dict[str, Any],
) -> None:
    world["standing"].add("m1")
    with pytest.raises(ConnectionError, match=r"^the database is gone$"):
        async with _claimed(["m1", "m2"]):
            raise ConnectionError("the database is gone")
    assert [call[:2] for call in world["calls"]] == [("claim", "m1"), ("claim", "m2"), ("drop", "m2")]

    world["calls"].clear()
    async with _claimed(["m1"]):
        pass
    assert [call[:2] for call in world["calls"]] == [("claim", "m1"), ("settle", "m1")]


async def test_a_settle_that_fails_after_the_write_is_logged_under_the_record_s_kind_and_the_record_stands(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    world["settle_fails"] = True
    with caplog.at_level(logging.ERROR, logger=record_media_claims.__name__):
        async with _claimed(["m1"]):
            pass
    assert "media: the schedule morning is written; the settle of its claim on media m1 failed" in caplog.text


async def test_a_drop_that_fails_is_logged_the_writes_error_raised_and_the_other_claims_dropped(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    world["drop_fails"]["m1"] = ConnectionError("the media store is gone")
    world["refused"].add("m3")
    with caplog.at_level(logging.ERROR, logger=record_media_claims.__name__):
        with pytest.raises(BadRequestError, match=r"^media m3 is unknown, expired or not yours$"):
            async with _claimed(["m1", "m2", "m3"]):
                pass
        with pytest.raises(ValueError, match=r"^the write failed$"):
            async with _claimed(["m1", "m2"]):
                raise ValueError("the write failed")
    assert [call[:2] for call in world["calls"] if call[0] == "drop"] == [("drop", "m1"), ("drop", "m2")] * 2
    assert caplog.text.count("the schedule morning is not written; the drop of its claim on media m1 failed") == 2


async def test_a_cancel_while_a_claim_is_dropped_cancels(world: dict[str, Any]) -> None:
    world["drop_fails"]["m1"] = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        async with _claimed(["m1"]):
            raise ValueError("the write failed")
