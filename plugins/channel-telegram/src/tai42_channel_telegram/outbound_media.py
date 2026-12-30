"""The bytes of a file a send uploads: read from the platform's own store, or fetched from the web."""

from __future__ import annotations

import mimetypes
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError
from tai42_contract.interactions import served_media_id
from tai42_contract.interactions.models import MediaItem
from tai42_kit.interactions import media_ingest_settings
from tai42_kit.net import MediaFetchError, UrlGuardError, fetch_media
from tai42_kit.net.request_body import RequestBodyTooLargeError

from tai42_channel_telegram.client import FilePart

# RFC 2046's type for bytes nothing more is known of.
_UNKNOWN_MIME_TYPE = "application/octet-stream"


async def file_part(item: MediaItem, field: str) -> FilePart:
    """The upload of the file ``item`` in the form field ``field``, within the platform's cap for its kind.

    A file that cannot be read or fetched, or is over the cap, raises
    :class:`~tai42_contract.channels.ChannelDeliveryError`, retryable where the fetch may succeed later.
    """
    media_id = served_media_id(item.url)
    if media_id is None:
        content, mime_type = await _fetched(item)
        name = unquote(PurePosixPath(urlsplit(item.url).path).name)
    else:
        content, mime_type = await _stored(item, media_id)
        # The path of a stored file ends in its id, which opens the file to whoever holds it.
        name = ""
    fallback = f"{item.kind.value}{mimetypes.guess_extension(mime_type) or ''}"
    return FilePart(field, item.filename or name or fallback, content, mime_type)


async def _stored(item: MediaItem, media_id: str) -> tuple[bytes, str]:
    try:
        stored = await tai42_app.media.read_media(media_id, max_bytes=_cap(item))
    except Exception as exc:
        raise ChannelDeliveryError(
            f"the stored {item.kind.value} could not be read: {type(exc).__name__}: {exc}"
        ) from exc
    return stored.data, stored.mime


async def _fetched(item: MediaItem) -> tuple[bytes, str]:
    try:
        content, mime_type = await fetch_media(item.url, follow_redirects=True, max_bytes=_cap(item))
    except (MediaFetchError, UrlGuardError, RequestBodyTooLargeError) as exc:
        raise ChannelDeliveryError(
            f"the {item.kind.value} could not be fetched: {exc}",
            retryable=isinstance(exc, MediaFetchError) and exc.transient,
        ) from exc
    return content, mime_type or _UNKNOWN_MIME_TYPE


def _cap(item: MediaItem) -> int:
    return media_ingest_settings().cap_for(item.kind)
