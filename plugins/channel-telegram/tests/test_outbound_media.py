"""The bytes of an uploaded file: the platform's store or the web, bounded by the kind's cap, and its name."""

from __future__ import annotations

import pytest
from tai42_contract.channels import ChannelDeliveryError
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, StoredMedia
from tai42_contract.interactions.models import MediaItem, MediaKind
from tai42_kit.net import MediaFetchError, UrlGuardError
from tai42_kit.settings import reset_all_settings

from tai42_channel_telegram.client import FilePart
from tai42_channel_telegram.outbound_media import file_part

_MEDIA_ID = "m" * 43
_PDF_URL = "https://cdn.test/files/the%20report.pdf?sig=abc"


@pytest.mark.parametrize("base", ["", "https://example.test"])
async def test_a_stored_file_is_read_in_process_under_its_kinds_cap(media, media_fetch, base: str):
    media.stored[_MEDIA_ID] = StoredMedia(mime="text/csv", data=b"a,b")
    item = MediaItem(kind=MediaKind.DOCUMENT, url=f"{base}{MEDIA_ROUTE_PREFIX}{_MEDIA_ID}", filename="rows.csv")

    assert await file_part(item, "document") == FilePart("document", "rows.csv", b"a,b", "text/csv")
    assert media.read_calls == [(_MEDIA_ID, 25 * 1024 * 1024)]
    assert media_fetch.calls == []


async def test_a_stored_file_with_no_name_is_named_by_its_kind_never_its_id(media):
    media.stored[_MEDIA_ID] = StoredMedia(mime="application/pdf", data=b"%PDF")
    part = await file_part(MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{_MEDIA_ID}"), "document")
    assert part.filename == "document.pdf"


async def test_a_web_file_is_fetched_through_its_redirects_under_its_kinds_cap(media, media_fetch):
    media_fetch.served[_PDF_URL] = (b"%PDF", "application/pdf")

    part = await file_part(MediaItem(kind=MediaKind.DOCUMENT, url=_PDF_URL), "document")

    assert part == FilePart("document", "the report.pdf", b"%PDF", "application/pdf")
    assert media_fetch.calls == [(_PDF_URL, {"follow_redirects": True, "max_bytes": 25 * 1024 * 1024})]
    assert media.read_calls == []


async def test_a_web_file_of_no_stated_type_and_no_name_still_uploads(media_fetch):
    media_fetch.served["https://cdn.test/"] = (b"x", None)
    part = await file_part(MediaItem(kind=MediaKind.VIDEO, url="https://cdn.test/"), "video")
    assert (part.filename, part.mime_type) == ("video.bin", "application/octet-stream")


@pytest.mark.parametrize(
    ("fault", "retryable"),
    [
        (MediaFetchError(host="cdn.test", status_code=503), True),
        (MediaFetchError(host="cdn.test", status_code=404), False),
        (UrlGuardError("host 'cdn.test' is not public"), False),
    ],
    ids=["unavailable", "missing", "refused-host"],
)
async def test_a_failed_fetch_is_the_sends_failure(media_fetch, fault: Exception, retryable: bool):
    media_fetch.faults[_PDF_URL] = fault
    with pytest.raises(ChannelDeliveryError, match="could not be fetched") as excinfo:
        await file_part(MediaItem(kind=MediaKind.DOCUMENT, url=_PDF_URL), "document")
    assert excinfo.value.retryable is retryable
    assert "sig=abc" not in str(excinfo.value)


async def test_a_file_over_its_kinds_cap_is_the_sends_failure(media, media_fetch, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MEDIA_INGEST_MAX_IMAGE_BYTES", "4")
    reset_all_settings()
    media.stored[_MEDIA_ID] = StoredMedia(mime="image/png", data=b"12345")
    for url in (f"{MEDIA_ROUTE_PREFIX}{_MEDIA_ID}", "https://cdn.test/a.png"):
        with pytest.raises(ChannelDeliveryError) as excinfo:
            await file_part(MediaItem(kind=MediaKind.IMAGE, url=url), "photo")
        assert excinfo.value.retryable is False


async def test_a_stored_file_that_is_gone_or_a_broken_store_is_the_sends_failure(media, monkeypatch):
    item = MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{_MEDIA_ID}")
    with pytest.raises(ChannelDeliveryError, match="could not be read: MediaNotFoundError"):
        await file_part(item, "document")

    async def broken(media_id: str, *, max_bytes: int) -> StoredMedia:
        raise RuntimeError("store down")

    monkeypatch.setattr(media, "read_media", broken)
    with pytest.raises(ChannelDeliveryError, match="could not be read: RuntimeError"):
        await file_part(item, "document")
