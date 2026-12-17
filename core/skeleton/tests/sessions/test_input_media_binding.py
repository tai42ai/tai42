"""An input's attachments: claimed around its write, dropped where it fails, settled once it is written."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind

from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions.media_claims import media_refusal
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions import media_binding


def _meta(media_id: str, *, kind: MediaKind = MediaKind.DOCUMENT, **over: Any) -> InboundMediaMeta:
    fields: dict[str, Any] = {
        "media_id": media_id,
        "mime": "application/pdf",
        "size": 3,
        "sha256": "0" * 64,
        "filename": "f.pdf",
        "kind": kind,
        "storage_path": f"inbound-media/{media_id}",
        "pending": True,
        "owner_channel_id": "",
        "owner_participant_identity": "",
        "owner_principal": "alice",
    }
    return InboundMediaMeta(**{**fields, **over})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"metas": {}, "held": set(), "refused": set(), "calls": [], "settle_fails": False}

    async def get(media_id: str) -> InboundMediaMeta | None:
        return state["metas"].get(media_id)

    async def claim(media_id: str, *, kind: str, record_id: str, principal: str) -> bool:
        state["calls"].append(("claim", media_id, kind, record_id, principal))
        if media_id in state["refused"]:
            raise media_refusal(media_id)
        return media_id not in state["held"]

    async def drop(media_id: str, *, kind: str, record_id: str) -> None:
        state["calls"].append(("drop", media_id, kind, record_id))

    async def settle(media_id: str, *, kind: str, record_id: str) -> None:
        state["calls"].append(("settle", media_id, kind, record_id))
        if state["settle_fails"]:
            raise ConnectionError("the media store is gone")

    monkeypatch.setattr(
        media_binding, "get_conversations_manager", lambda: SimpleNamespace(media_meta=SimpleNamespace(get=get))
    )
    monkeypatch.setattr(media_binding, "claim_media", claim)
    monkeypatch.setattr(media_binding, "drop_media_claim", drop)
    monkeypatch.setattr(media_binding, "settle_media_claim", settle)
    kind = SimpleNamespace(capabilities=SimpleNamespace(images=False))
    monkeypatch.setattr(media_binding, "kind_reads_images", lambda name: kind.capabilities.images)
    state["kind"] = kind
    return state


_RECORD: Any = SimpleNamespace(kind="scripted")


async def _written(media_ids: list[str]) -> None:
    async with media_binding.claimed_input_media(_RECORD, "in-1", media_ids, principal="alice"):
        pass


async def test_each_attachment_is_claimed_before_the_write_and_a_claimed_one_settled_after_it(
    world: dict[str, Any],
) -> None:
    world["held"].add("m2")
    await _written(["m1", "m2"])
    assert world["calls"] == [
        ("claim", "m1", "input", "in-1", "alice"),
        ("claim", "m2", "input", "in-1", "alice"),
        ("settle", "m1", "input", "in-1"),
    ]


async def test_a_write_that_fails_drops_every_attachment_s_claim_and_settles_none(world: dict[str, Any]) -> None:
    with pytest.raises(ConnectionError, match=r"^the database is gone$"):
        async with media_binding.claimed_input_media(_RECORD, "in-1", ["m1", "m2"], principal="alice"):
            raise ConnectionError("the database is gone")
    assert [call[:2] for call in world["calls"]] == [("claim", "m1"), ("claim", "m2"), ("drop", "m1"), ("drop", "m2")]


async def test_an_attachment_no_claim_takes_refuses_the_write_dropping_the_claims_made(world: dict[str, Any]) -> None:
    world["refused"].add("m2")
    with pytest.raises(BadRequestError, match=r"^media m2 is unknown, expired or not yours$"):
        await _written(["m1", "m2"])
    assert [call[:2] for call in world["calls"]] == [("claim", "m1"), ("claim", "m2"), ("drop", "m1"), ("drop", "m2")]


async def test_a_settle_that_fails_after_the_write_is_logged_and_the_input_stands(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    world["settle_fails"] = True
    with caplog.at_level(logging.ERROR, logger=media_binding.__name__):
        await _written(["m1"])
    assert "input in-1 is written; the settle of its claim on media m1 failed" in caplog.text


async def test_an_image_is_refused_for_a_kind_without_images_before_any_claim(world: dict[str, Any]) -> None:
    world["metas"]["m1"] = _meta("m1", kind=MediaKind.IMAGE)
    with pytest.raises(BadRequestError, match=r"^kind scripted accepts no images$"):
        await _written(["m1"])
    assert world["calls"] == []
    world["kind"].capabilities.images = True
    await _written(["m1"])
    assert [call[0] for call in world["calls"]] == ["claim", "settle"]


@pytest.mark.parametrize(
    "meta",
    [_meta("m1"), _meta("m1", pending=False, owner_principal=None, bound_record_id="msg")],
    ids=["the principal's pending upload", "a channel message's media"],
)
async def test_a_shaped_input_s_media_is_admitted_with_no_claim(world: dict[str, Any], meta: InboundMediaMeta) -> None:
    world["metas"]["m1"] = meta
    assert await media_binding.admit_input_media(_RECORD, ["m1"], principal="alice") == [meta]
    assert world["calls"] == []


@pytest.mark.parametrize("meta", [None, _meta("m1", owner_principal="bob")], ids=["unknown", "another's upload"])
async def test_a_shaped_input_s_media_not_the_principal_s_is_refused(world: dict[str, Any], meta: Any) -> None:
    if meta is not None:
        world["metas"]["m1"] = meta
    with pytest.raises(BadRequestError, match=r"^media m1 is unknown, expired or not yours$"):
        await media_binding.admit_input_media(_RECORD, ["m1"], principal="alice")
