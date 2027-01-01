"""Resolve a content source to bytes, a file or an image.

A source is a served reference of this deployment, an ``http(s)`` URL, a ``data:`` URI or a storage
id. :class:`SourceLoader` is the one resolver every content read funnels through, so the storage id of
every storage read is root-contained at one seam. The storage is resolved only when a storage id
is read: a URL or a ``data:`` URI loads with no storage registered.
"""

import asyncio
import mimetypes
from collections.abc import Awaitable, Callable
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from tai42_contract.interactions import MediaNotFoundError, MediaStoreUnavailableError, MediaTooLargeError
from tai42_contract.storage import Storage
from tai42_contract.template import ImageReference
from tai42_kit.data_uri import data_uri, data_uri_type, read_data_uri
from tai42_kit.media import MediaBlock
from tai42_kit.net import UrlGuardError, fetch_url
from tai42_kit.template.path_guard import safe_template_path

from tai42_skeleton.template.errors import NoStorageProviderError, SourceRefusedError
from tai42_skeleton.template.settings import file_loading_settings

#: The id of the media a source serves on this deployment, or ``None`` for a source that is no served
#: reference of it.
type DeploymentMediaId = Callable[[str], str | None]


class ServedMedia(Protocol):
    """A served media as it is read: its type and its bytes."""

    @property
    def mime(self) -> str:
        """The media's type."""
        ...

    @property
    def data(self) -> bytes:
        """The media's bytes."""
        ...


class LoadServedMedia(Protocol):
    """Reads one served media of this deployment by its id."""

    def __call__(self, media_id: str, /, *, max_bytes: int | None) -> Awaitable[ServedMedia]:
        """The media ``media_id``, of at most ``max_bytes`` (``None``: no bound).

        Raises ``MediaNotFoundError`` for an id the deployment serves nothing under,
        ``MediaTooLargeError`` over ``max_bytes`` and ``MediaStoreUnavailableError`` where no
        storage provider is registered to read it from.
        """
        ...


def _scheme(source: str) -> str:
    """The URL scheme of ``source``, empty for none; an address that does not parse is refused."""
    try:
        return urlsplit(source).scheme
    except ValueError as exc:
        raise SourceRefusedError(f"Cannot resolve source {source!r}: {exc}") from exc


def _names_storage_id(source: str) -> bool:
    """Whether ``source`` is a bare storage id: no URL scheme and no embedded ``://``."""
    return _scheme(source) == "" and "://" not in source


def _assert_image(mime: str | None, source: object) -> None:
    """Guard the image-only media boundary: a resolved ``image/*`` mime is required."""
    if mime is None or not mime.startswith("image/"):
        raise ValueError(f"resolve_image requires an image resource; resolved mime {mime!r} for {source!r}")


class SourceLoader:
    """Load a source as ``(bytes, mime)``, as extracted text or media, or as an addressable image.

    ``storage`` returns the active Storage provider, raising when none is registered;
    ``check_use`` is asked before every storage id is read, and raises ``FileNotFoundError`` for an
    id the reader may not use as a source, as for one not stored. ``deployment_media_id`` names the
    media a source serves on this deployment, which ``load_served_media`` reads.
    """

    def __init__(
        self,
        storage: Callable[[], Storage],
        check_use: Callable[[str], Awaitable[None]],
        deployment_media_id: DeploymentMediaId,
        load_served_media: LoadServedMedia,
    ) -> None:
        """Read storage ids through the provider ``storage`` returns, each once ``check_use`` passes it.

        A source ``deployment_media_id`` names a media for is read with ``load_served_media``.
        """
        self._storage = storage
        self._check_use = check_use
        self._deployment_media_id = deployment_media_id
        self._load_served_media = load_served_media

    async def load(self, source: str, *, with_mime: bool = True) -> tuple[bytes, str | None]:
        """Resolve ``source`` to ``(bytes, mime)`` — the unified content resolver.

        A served reference of this deployment, the path or the full link, is asked for
        first and read in the process, with no request sent; one that serves nothing raises
        ``FileNotFoundError``. Any other source's kind is disambiguated UP FRONT by
        ``urlsplit(source).scheme``, never by a try/fallback (which would swallow
        storage's loud ``FileNotFoundError``):

        - ``http`` / ``https`` -> fetched over the SSRF-pinned :func:`fetch_url`.
        - ``data`` -> the inline ``data:`` URI is decoded (no network/storage).
        - empty scheme -> a storage ``id``/path (``Storage.load_object``, the bytes
          and the mime in one read). The empty-scheme branch runs the
          bare id through :func:`safe_template_path` first, enforcing root
          containment on the id (an ``UnsafeTemplatePathError`` propagates loudly),
          so every read that funnels here is guarded at this one seam.

        Any other scheme (``file:``, ``ftp:``) or an id containing ``://`` is
        ambiguous and refused rather than being guessed. An address that is refused —
        one of these, a malformed one, or one the URL guard blocks — raises
        :class:`~tai42_skeleton.template.errors.SourceRefusedError`; each branch's
        other errors propagate.

        ``with_mime=False`` reads only the bytes (``Storage.load_bytes``) and returns
        ``mime`` as ``None`` for a storage id — for a caller that re-detects the
        type itself, so a backend whose ``load_object`` needs a second read for the
        type (the contract default, a ``stat``) makes none. A served media and
        http/data sources carry their mime inline, so the flag is a no-op for them.
        """
        served = await self._load_served(source, max_bytes=None)
        if served is not None:
            return served.data, served.mime
        if _names_storage_id(source):
            return await self.load_stored(source, with_mime=with_mime)
        return await self._load_address(source)

    async def _load_served(self, source: str, *, max_bytes: int | None) -> ServedMedia | None:
        """The media ``source`` serves on this deployment, or ``None`` where it is no served reference of it.

        ``max_bytes`` is the reader's bound, ``None`` for none; a media over it raises ``MediaTooLargeError``.
        A media that is not served raises ``FileNotFoundError``, as an id not stored, and the texts
        never carry the media id.
        """
        media_id = self._deployment_media_id(source)
        if media_id is None:
            return None
        try:
            return await self._load_served_media(media_id, max_bytes=max_bytes)
        except MediaNotFoundError as exc:
            raise FileNotFoundError("the served reference names no media of this deployment") from exc
        except MediaStoreUnavailableError as exc:
            raise NoStorageProviderError from exc

    async def _load_address(self, source: str) -> tuple[bytes, str | None]:
        """Read an ``http(s)`` or ``data:`` address as ``(bytes, mime)``; any other is refused."""
        scheme = _scheme(source)
        if scheme in ("http", "https"):
            try:
                return await fetch_url(source)
            except (UrlGuardError, httpx.InvalidURL, httpx.UnsupportedProtocol) as exc:
                raise SourceRefusedError(str(exc)) from exc
        if scheme == "data":
            try:
                inline = read_data_uri(source)
                return inline.content(), inline.mime
            except ValueError as exc:
                raise SourceRefusedError(f"Cannot read the data: address: {exc}") from exc
        raise SourceRefusedError(
            f"Cannot resolve source {source!r}: only http(s) URLs, data URIs, bare storage ids and the "
            "references of files this deployment serves are supported (a file:/ftp: scheme or an embedded '://' is "
            "rejected)."
        )

    async def load_stored(self, path: str, *, with_mime: bool = True) -> tuple[bytes, str | None]:
        """Read the stored object at storage id ``path`` as ``(bytes, mime)``.

        ``path`` is always a storage id, never a URL, whatever characters it holds.
        A storage id is a caller-supplied logical key, so root containment is
        enforced before it reaches the provider (an ``UnsafeTemplatePathError``
        propagates); every storage read, including :meth:`load`'s storage branch,
        is guarded at this one seam, and asked of ``check_use`` before it is read.
        ``with_mime`` is as in :meth:`load`.
        """
        safe_template_path(path)
        await self._check_use(path)
        if not with_mime:
            return await self._storage().load_bytes(path), None
        stored = await self._storage().load_object(path)
        return stored.data, stored.content_type

    async def load_file(self, source: str) -> str | MediaBlock:
        """Load ``source`` and decode it to extracted text OR a ``MediaBlock``.

        Resolves the bytes as :meth:`load` does, the type being re-detected here with
        Magika so no storage mime is read; a served reference and a storage id are read
        bounded by the ``FILE_LOADING_MAX_BYTES`` cap, so an object of the storage over it is
        refused without being read whole. The bytes are then dispatched through the type registry (the opt-in
        ``files`` extra). Bytes of an unknown type, over the size cap, detected as text
        but not UTF-8, or refused by their extractor raise
        :class:`~tai42_skeleton.template.errors.ContentNotLoadableError`. Without the ``files`` extra it raises
        :class:`~tai42_skeleton.template.errors.FilesNotConfiguredError` before any read.
        """
        from tai42_skeleton.template.file_loading import load_content, over_cap_error, read_within_cap

        cap = file_loading_settings().max_bytes
        try:
            served = await self._load_served(source, max_bytes=cap)
        except MediaTooLargeError as exc:
            raise over_cap_error(cap) from exc
        if served is not None:
            data = served.data
        elif _names_storage_id(source):
            safe_template_path(source)
            await self._check_use(source)
            data = await read_within_cap(self._storage(), source)
        else:
            data, _mime = await self._load_address(source)
        return await asyncio.to_thread(load_content, data, source)

    async def resolve_image(self, source: str | bytes) -> ImageReference:
        """Resolve an image reference to an addressable image with its asserted mime.

        Image-only: the resolved mime must be ``image/*`` or it raises. Per source
        kind, without a wasteful download:

        - a public ``http(s)`` URL is passed through unchanged (the model
          dereferences it) with its suffix mime; a non-``image/*`` URL suffix raises
          here, an indeterminable one passes through with no mime.
        - a ``data:`` URI's mediatype is asserted ``image/*`` and passed through.
        - a storage ``id`` or the path of a served reference (or raw ``bytes``) is loaded and
          emitted as a base64 ``data:`` URI that always carries a resolved image mime.
        """
        if isinstance(source, bytes):
            from tai42_skeleton.template.file_loading import detect_mime

            mime = detect_mime(source)
            _assert_image(mime, "<bytes>")
            if mime is None:
                raise AssertionError
            return ImageReference(url=data_uri(source, mime), mime=mime)

        parts = urlsplit(source)
        scheme = parts.scheme
        if scheme in ("http", "https"):
            mime, _ = mimetypes.guess_type(parts.path)
            if mime is not None and not mime.startswith("image/"):
                raise ValueError(
                    f"resolve_image requires an image resource; URL suffix mime is {mime!r} for {source!r}"
                )
            return ImageReference(url=source, mime=mime)
        if scheme == "data":
            mime = data_uri_type(source)
            _assert_image(mime, source)
            return ImageReference(url=source, mime=mime)

        # Storage id or served path (empty scheme), or a bad scheme -> load() validates and raises.
        data, mime = await self.load(source)
        _assert_image(mime, source)
        if mime is None:
            raise AssertionError
        return ImageReference(url=data_uri(data, mime), mime=mime)
