"""Tests for the served-media ingestion result/origin models and the error family."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    IngestedMedia,
    MediaError,
    MediaItem,
    MediaKind,
    MediaNotFoundError,
    MediaOrigin,
    MediaSourceReadError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
    MediaTypeNotAllowedError,
    PrincipalMediaOrigin,
)

_MEDIA_ITEM = MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,iVBORw0KGgo=")


def test_ingested_media_and_origin_construct():
    pending_origin = MediaOrigin(channel_id="c-1", participant_identity="p-1")
    assert pending_origin.message_id is None

    bound_origin = MediaOrigin(channel_id="c-1", participant_identity="p-1", message_id="m-1")
    assert bound_origin.message_id == "m-1"

    ingested = IngestedMedia(
        item=_MEDIA_ITEM,
        media_id="id-43",
        size=1024,
        sha256="deadbeef",
        mime="image/png",
    )
    assert ingested.pending is False
    assert ingested.item is _MEDIA_ITEM
    assert ingested.media_id == "id-43"
    assert ingested.size == 1024
    assert ingested.sha256 == "deadbeef"
    assert ingested.mime == "image/png"

    pending = IngestedMedia(item=_MEDIA_ITEM, media_id="id-43", size=1, sha256="x", mime="image/png", pending=True)
    assert pending.pending is True


def test_a_principal_s_origin_names_its_principal_and_its_record():
    origin = PrincipalMediaOrigin(principal="alice", record_id="r-1")
    assert (origin.principal, origin.record_id) == ("alice", "r-1")


@pytest.mark.parametrize("blank", ["principal", "record_id"])
def test_a_principal_s_origin_refuses_a_blank_name(blank: str):
    with pytest.raises(ValidationError, match=blank):
        PrincipalMediaOrigin.model_validate({"principal": "alice", "record_id": "r-1", blank: ""})


def test_media_error_family_derives_from_base():
    for cls in (
        MediaTooLargeError,
        MediaTypeNotAllowedError,
        MediaStoreUnavailableError,
        MediaSourceReadError,
        MediaNotFoundError,
    ):
        assert issubclass(cls, MediaError)


def test_media_errors_importable_from_public_path():
    import tai42_contract.interactions as interactions

    names = [
        "MediaError",
        "MediaTooLargeError",
        "MediaTypeNotAllowedError",
        "MediaStoreUnavailableError",
        "MediaSourceReadError",
        "MediaNotFoundError",
    ]
    for name in names:
        assert hasattr(interactions, name)
        assert name in interactions.__all__


def test_media_error_kinds():
    assert MediaError("x").__tai_error_kind__ is ErrorKind.UPSTREAM_ERROR
    assert MediaTooLargeError("x").__tai_error_kind__ is ErrorKind.BAD_INPUT
    assert MediaTypeNotAllowedError("x").__tai_error_kind__ is ErrorKind.BAD_INPUT
    assert MediaStoreUnavailableError("x").__tai_error_kind__ is ErrorKind.UNAVAILABLE
    assert MediaSourceReadError("x").__tai_error_kind__ is ErrorKind.UPSTREAM_ERROR
    assert MediaNotFoundError("x").__tai_error_kind__ is ErrorKind.NOT_FOUND
