"""Resolve a content source — an ``http(s)`` URL, a ``data:`` URI or a storage id — to bytes, a file or an image.

:class:`SourceLoader` is the one resolver every content read funnels through, so the storage id of
every storage read is root-contained at one seam. The storage is resolved only when a storage id
is read: a URL or a ``data:`` URI loads with no storage registered.
"""

import asyncio
import mimetypes
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx
from tai42_contract.storage import Storage
from tai42_contract.template import ImageReference
from tai42_kit.data_uri import data_uri, data_uri_type, read_data_uri
from tai42_kit.media import MediaBlock
from tai42_kit.net import UrlGuardError, fetch_url
from tai42_kit.template.path_guard import safe_template_path

from tai42_skeleton.template.errors import SourceRefusedError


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
    id the reader may not use as a source, as for one not stored.
    """

    def __init__(self, storage: Callable[[], Storage], check_use: Callable[[str], Awaitable[None]]) -> None:
        """Read storage ids through the provider ``storage`` returns, each once ``check_use`` passes it."""
        self._storage = storage
        self._check_use = check_use

    async def load(self, source: str, *, with_mime: bool = True) -> tuple[bytes, str | None]:
        """Resolve ``source`` to ``(bytes, mime)`` — the unified content resolver.

        The source kind is disambiguated UP FRONT by ``urlsplit(source).scheme``,
        never by a try/fallback (which would swallow storage's loud
        ``FileNotFoundError``):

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
        type (the contract default, a ``stat``) makes none. http/data sources carry
        their mime inline, so the flag is a no-op for them.
        """
        if _names_storage_id(source):
            return await self.load_stored(source, with_mime=with_mime)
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
            f"Cannot resolve source {source!r}: only http(s) URLs, data URIs, and bare "
            "storage ids are supported (a file:/ftp: scheme or an embedded '://' is rejected)."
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
        Magika so no storage mime is read; a storage id is read bounded by the
        ``FILE_LOADING_MAX_BYTES`` cap, so an object over it is refused without being
        read whole. The bytes are then dispatched through the type registry (the opt-in
        ``files`` extra). Bytes of an unknown type, over the size cap, detected as text
        but not UTF-8, or refused by their extractor raise
        :class:`ContentNotLoadableError`. Without the ``files`` extra it raises
        :class:`~tai42_skeleton.template.errors.FilesNotConfiguredError` before any read.
        """
        from tai42_skeleton.template.file_loading import load_content, read_within_cap

        if _names_storage_id(source):
            safe_template_path(source)
            await self._check_use(source)
            data = await read_within_cap(self._storage(), source)
        else:
            data, _mime = await self.load(source, with_mime=False)
        return await asyncio.to_thread(load_content, data, source)

    async def resolve_image(self, source: str | bytes) -> ImageReference:
        """Resolve an image reference to an addressable image with its asserted mime.

        Image-only: the resolved mime must be ``image/*`` or it raises. Per source
        kind, without a wasteful download:

        - a public ``http(s)`` URL is passed through unchanged (the model
          dereferences it) with its suffix mime; a non-``image/*`` URL suffix raises
          here, an indeterminable one passes through with no mime.
        - a ``data:`` URI's mediatype is asserted ``image/*`` and passed through.
        - a storage ``id`` (or raw ``bytes``) is loaded and emitted as a base64
          ``data:`` URI that always carries a resolved image mime.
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

        # Storage id (empty scheme) or a bad scheme -> load() validates and raises.
        data, mime = await self.load(source)
        _assert_image(mime, source)
        if mime is None:
            raise AssertionError
        return ImageReference(url=data_uri(data, mime), mime=mime)
