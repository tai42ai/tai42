"""An input's attachments: claimed for the input around its write, an image refused before any claim for a kind
reading none.

A media a step of an input's shaping adds is admitted only where the platform holds it, with no claim; one the input's
own attachments name is not admitted again.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind

from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.interactions import media_claims, record_media_claims
from tai42_skeleton.interactions.media_claims import MediaClaimed
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions import input_media
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine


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
    state: dict[str, Any] = {"metas": {}, "calls": []}

    async def get(media_id: str) -> InboundMediaMeta | None:
        return state["metas"].get(media_id)

    async def claim(media_id: str, *, kind: str, record_id: str, principal: str) -> MediaClaimed:
        state["calls"].append(("claim", media_id, kind, record_id, principal))
        return MediaClaimed.MADE

    async def settle(media_id: str, *, kind: str, record_id: str) -> None:
        state["calls"].append(("settle", media_id, kind, record_id))

    async def score(media_id: str) -> float:
        return time.time() + 3600

    store = SimpleNamespace(get=get, score=score)
    monkeypatch.setattr(input_media, "get_conversations_manager", lambda: SimpleNamespace(media_meta=store))
    monkeypatch.setattr(media_claims, "get_conversations_manager", lambda: SimpleNamespace(media_meta=store))
    monkeypatch.setattr(record_media_claims, "claim_media", claim)
    monkeypatch.setattr(record_media_claims, "settle_media_claim", settle)
    kind = SimpleNamespace(capabilities=SimpleNamespace(images=False))
    monkeypatch.setattr(input_media, "kind_reads_images", lambda name: kind.capabilities.images)
    state["kind"] = kind
    return state


_RECORD: Any = SimpleNamespace(kind="scripted")


async def _written(media_ids: list[str]) -> None:
    async with input_media.claimed_input_media(_RECORD, "in-1", media_ids, principal="alice"):
        pass


async def test_each_attachment_is_claimed_for_the_input_before_its_write_and_settled_after_it(
    world: dict[str, Any],
) -> None:
    await _written(["m1"])
    assert world["calls"] == [("claim", "m1", "input", "in-1", "alice"), ("settle", "m1", "input", "in-1")]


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
    [
        _meta("m1", pending=False, owner_principal=None, bound_record_id="msg"),
        _meta("m1", pending=False, owner_principal="bob", bound_record_kind="input", bound_record_id="in-0"),
    ],
    ids=["a channel message's media", "another input's media"],
)
async def test_a_media_a_record_holds_is_admitted_to_a_shaped_input_with_no_claim(
    world: dict[str, Any], meta: InboundMediaMeta
) -> None:
    world["metas"]["m1"] = meta
    assert await input_media.admit_step_media(ShapedInput(attachments=["m1"]), principal="alice") == [meta.kind]
    assert world["calls"] == []


async def test_the_principal_s_own_pending_upload_is_refused_to_a_shaped_input(world: dict[str, Any]) -> None:
    world["metas"]["m1"] = _meta("m1")
    with pytest.raises(BadRequestError, match=r"^media m1 is a pending upload no record holds: "):
        await input_media.admit_step_media(ShapedInput(attachments=["m1"]), principal="alice")
    assert world["calls"] == []


@pytest.mark.parametrize("meta", [None, _meta("m1", owner_principal="bob")], ids=["unknown", "another's upload"])
async def test_a_shaped_input_s_media_not_the_principal_s_is_refused(world: dict[str, Any], meta: Any) -> None:
    if meta is not None:
        world["metas"]["m1"] = meta
    with pytest.raises(BadRequestError, match=r"^media m1 is unknown, expired or not yours$"):
        await input_media.admit_step_media(ShapedInput(attachments=["m1"]), principal="alice")


async def test_an_attachment_the_input_s_own_attachments_name_is_not_admitted_again(world: dict[str, Any]) -> None:
    world["metas"]["m1"] = _meta("m1")
    assert await input_media.admit_step_media(ShapedInput(attachments=["m1"]), principal="alice", admitted=["m1"]) == []


async def test_the_principal_s_pending_upload_a_line_names_is_refused(world: dict[str, Any]) -> None:
    world["metas"]["m1"] = _meta("m1")
    shaped = ShapedInput(text="hi", unseen=[ShapedLine(role="user", content="a file", attachments=["m1"])])
    with pytest.raises(BadRequestError, match=r"^media m1 is a pending upload no record holds: "):
        await input_media.admit_step_media(shaped, principal="alice")
