"""An input's attachments: the principal's pending media bound, any other refused, an image for a kind reading none."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind

from tai42_skeleton.conversations.media_meta import InboundMediaMeta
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
    state: dict[str, Any] = {"metas": {}, "bound": [], "images": False}

    async def get(media_id: str) -> InboundMediaMeta | None:
        return state["metas"].get(media_id)

    async def bind(media_id: str, *, principal: str, input_id: str) -> InboundMediaMeta:
        state["bound"].append((media_id, principal, input_id))
        return state["metas"][media_id]

    manager = SimpleNamespace(media_meta=SimpleNamespace(get=get))
    monkeypatch.setattr(media_binding, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(media_binding, "bind_media_to_input", bind)
    kind = SimpleNamespace(capabilities=SimpleNamespace(images=False))
    monkeypatch.setattr(media_binding, "kind_reads_images", lambda name: kind.capabilities.images)
    state["kind"] = kind
    return state


_RECORD: Any = SimpleNamespace(kind="scripted")


async def test_the_caller_s_pending_media_is_bound_to_the_input(world: dict[str, Any]) -> None:
    world["metas"]["m1"] = _meta("m1")
    await media_binding.bind_input_media(_RECORD, "in-1", ["m1"], principal="alice", route_delivered=False)
    assert world["bound"] == [("m1", "alice", "in-1")]


@pytest.mark.parametrize(
    "meta",
    [None, _meta("m1", owner_principal="bob"), _meta("m1", pending=False, owner_principal=None, bound_record_id="msg")],
)
async def test_a_media_not_the_caller_s_pending_one_is_refused(world: dict[str, Any], meta: Any) -> None:
    if meta is not None:
        world["metas"]["m1"] = meta
    with pytest.raises(BadRequestError, match=r"^media m1 is unknown, expired or not yours$"):
        await media_binding.bind_input_media(_RECORD, "in-1", ["m1"], principal="alice", route_delivered=False)
    assert world["bound"] == []


async def test_a_route_delivered_input_keeps_its_message_s_media(world: dict[str, Any]) -> None:
    world["metas"]["m1"] = _meta("m1", pending=False, owner_principal=None, bound_record_id="msg")
    await media_binding.bind_input_media(_RECORD, "in-1", ["m1"], principal="alice", route_delivered=True)
    assert world["bound"] == []


async def test_an_image_is_refused_for_a_kind_without_images(world: dict[str, Any]) -> None:
    world["metas"]["m1"] = _meta("m1", kind=MediaKind.IMAGE)
    with pytest.raises(BadRequestError, match=r"^kind scripted accepts no images$"):
        await media_binding.bind_input_media(_RECORD, "in-1", ["m1"], principal="alice", route_delivered=False)
    world["kind"].capabilities.images = True
    await media_binding.bind_input_media(_RECORD, "in-1", ["m1"], principal="alice", route_delivered=False)
    assert world["bound"] == [("m1", "alice", "in-1")]
