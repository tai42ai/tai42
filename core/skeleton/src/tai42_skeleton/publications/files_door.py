"""The files of a publication's version, served at a published host as the publisher stored them."""

from __future__ import annotations

import mimetypes
import re
from dataclasses import dataclass
from typing import Final

from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.publications import PublicationVersionBody
from tai42_contract.storage import Storage, canonical_store_key

from tai42_skeleton.access_control.path_canon import decoded_request_path
from tai42_skeleton.operations.storage_provider import require_storage_provider
from tai42_skeleton.publications.places import version_file_key, version_place
from tai42_skeleton.publications.visitor_pages import (
    NOTHING_HERE,
    file_url_path,
    files_page,
    not_served,
    visitor_page,
)

_METHODS: Final = ("GET", "HEAD")
_INDEX: Final = "index.html"
_UNKNOWN_TYPE: Final = "application/octet-stream"

#: One range of bytes; the digits are bounded because ``int`` refuses a text of thousands of them.
_ONE_RANGE: Final = re.compile(r"bytes=([0-9]{0,18})-([0-9]{0,18})", re.IGNORECASE)


@dataclass(frozen=True)
class _ServedVersion:
    """The version a request reads: the storage it stands in and the two tokens of its body."""

    storage: Storage
    store: str
    preview: str

    @property
    def etag(self) -> str:
        return f'"{self.store}.{self.preview}"'

    def key(self, path: str) -> str:
        """The key of the file at ``path``; ``ValueError`` where no file can stand at such a path."""
        return canonical_store_key(version_file_key(self.store, self.preview, path))

    async def paths(self) -> list[str]:
        """The path of every file of the version, below its place."""
        place = version_place(self.store, self.preview)
        return [key.removeprefix(f"{place}/") for key in await self.storage.list(place)]


@dataclass(frozen=True)
class _AskedRange:
    """The bytes from ``first`` to ``last``, or to the end without one; without ``first``, the ``last`` last bytes."""

    first: int | None
    last: int | None

    def within(self, size: int) -> range:
        """The positions asked for of an object of ``size`` bytes, empty where it has none of them."""
        if self.first is None:
            return range(max(size - (self.last or 0), 0), size)
        return range(self.first, size if self.last is None else min(self.last + 1, size))


async def serve_files(request: Request, body: PublicationVersionBody) -> Response:
    """The file, folder or root the request names in the version ``body`` records, which has content."""
    if body.preview is None:
        raise ValueError("a version with no content has no files to serve")
    if request.method not in _METHODS:
        return visitor_page(not_served(405), headers={"Allow": ", ".join(_METHODS)})
    version = _ServedVersion(require_storage_provider(), body.store, body.preview)
    path = decoded_request_path(request.scope).removeprefix("/")
    names_folder = path == "" or path.endswith("/")
    answer = await _object_answer(request, version, f"{path}{_INDEX}" if names_folder else path)
    if answer is not None:
        return answer
    if path == "":
        return await _root_without_index(request, version)
    if not names_folder and await _holds_file(version, f"{path}/{_INDEX}"):
        return _redirect(request, 301, f"{file_url_path(path)}/")
    return visitor_page(NOTHING_HERE)


async def _object_answer(request: Request, version: _ServedVersion, path: str) -> Response | None:
    """The answer of the file at ``path``, or ``None`` where the version has none there."""
    headers = {"ETag": version.etag, "Cache-Control": "no-cache", "Accept-Ranges": "bytes"}
    try:
        key = version.key(path)
        if _holds_tag(request, version.etag):
            await version.storage.stat(key)
            return Response(status_code=304, headers=headers)
        typed = {**headers, "Content-Type": mimetypes.guess_type(path)[0] or _UNKNOWN_TYPE}
        if request.method == "HEAD":
            size = (await version.storage.stat(key)).size
            return Response(headers={**typed, "Content-Length": str(size)})
        asked = _asked_range(request, version.etag)
        if asked is not None:
            return await _part_answer(version.storage, key, asked, typed)
        return Response(await version.storage.load_bytes(key), headers=typed)
    except (FileNotFoundError, ValueError):
        # A store refuses with ``ValueError`` a key it cannot hold: no file stands there either.
        return None


async def _part_answer(storage: Storage, key: str, asked: _AskedRange, headers: dict[str, str]) -> Response:
    size = (await storage.stat(key)).size
    part = asked.within(size)
    if not part:
        return visitor_page(not_served(416), headers={"Content-Range": f"bytes */{size}"})
    content = await storage.load_range(key, part.start, len(part))
    content_range = f"bytes {part.start}-{part.stop - 1}/{size}"
    return Response(content, status_code=206, headers={**headers, "Content-Range": content_range})


async def _root_without_index(request: Request, version: _ServedVersion) -> Response:
    """The root of a version with no page of its own: its one file's address, or the list of its files."""
    paths = await version.paths()
    if not paths:
        return visitor_page(NOTHING_HERE)
    if len(paths) == 1:
        return _redirect(request, 302, file_url_path(paths[0]))
    return files_page(paths)


async def _holds_file(version: _ServedVersion, path: str) -> bool:
    try:
        await version.storage.stat(version.key(path))
    except (FileNotFoundError, ValueError):
        return False
    return True


def _redirect(request: Request, status: int, url_path: str) -> Response:
    """A redirect to ``url_path`` that keeps the request's query string."""
    query = request.scope.get("query_string", b"").decode("latin-1")
    return Response(status_code=status, headers={"Location": f"{url_path}?{query}" if query else url_path})


def _holds_tag(request: Request, etag: str) -> bool:
    """Whether ``If-None-Match`` lists ``etag``, weakened by a proxy on the way or not."""
    listed = ",".join(request.headers.getlist("if-none-match")).split(",")
    return etag in (tag.strip().removeprefix("W/") for tag in listed)


def _asked_range(request: Request, etag: str) -> _AskedRange | None:
    """The one range of bytes the request asks of the file tagged ``etag``; ``None`` is the whole file."""
    if request.headers.get("if-range", etag) != etag:
        return None
    match = _ONE_RANGE.fullmatch(request.headers.get("range", ""))
    if match is None:
        return None
    first, last = (int(digits) if digits else None for digits in match.groups())
    if last is None:
        return None if first is None else _AskedRange(first, None)
    if first is not None and last < first:
        return None
    return _AskedRange(first, last)


__all__ = ["serve_files"]
