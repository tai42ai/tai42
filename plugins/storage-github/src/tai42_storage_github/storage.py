"""GitHub-backed :class:`~tai42_contract.storage.Storage` provider.

``stat``, ``load``, ``load_bytes`` and ``load_object`` are one Contents API call each
at the configured branch: the object form answers the size, the raw form every byte
of the file (GitHub stores no content type, so it is inferred from the path). GitHub
answers 404 for a repository or branch it will not show as well, so a 404 reads as a
missing file only once the branch answers.
``list`` of a directory reads only that directory's tree. ``load_range`` resolves the
branch's head commit through the Git refs API and reads the raw host at that
commit with a ``Range`` header, so a ranged read answers the branch's current
bytes. Writes use the Contents API (base64) and are capped below the API limit,
raising before the request rather than truncating. Every write and delete is a commit
on the branch, made in turn.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
from typing import Final, NamedTuple
from urllib.parse import quote

import httpx
from tai42_contract.app import tai42_app
from tai42_contract.byte_text import byte_count_text
from tai42_contract.storage import (
    ObjectStat,
    Storage,
    StoragePathConflictError,
    StoredObject,
    directory_prefix,
)
from tai42_kit.settings import NotConfiguredError

from tai42_storage_github.branch_commits import commit_in_turn
from tai42_storage_github.client import GithubHttpxClient
from tai42_storage_github.settings import GithubStorageSettings, github_storage_settings

logger = logging.getLogger(__name__)

# Conservative upload cap below GitHub's Contents API limit; an oversize file
# raises before the request. Reads are uncapped (the raw form serves every byte).
MAX_UPLOAD_BYTES = 1024 * 1024

# The Contents API answer forms: the object form carries ``type`` and ``size``; the
# raw form is the file's bytes, and a directory answers its JSON listing instead.
_OBJECT_FORM: Final = "application/vnd.github.object+json"
_RAW_FORM: Final = "application/vnd.github.raw+json"
_JSON_FORM: Final = "application/vnd.github+json"
_JSON: Final = "application/json"


class _Blob(NamedTuple):
    """A file in the branch's tree: its path and the blob sha a write or delete names."""

    path: str
    sha: str


def _path_segments(path: str) -> list[str]:
    """The segments of storage ``path``, dropping empty and stray-slash segments.

    A ``..`` segment is rejected loudly: preserved, it would climb out of the
    configured repo/branch base and let a caller-supplied path reach an arbitrary
    raw/contents/tree URL (path traversal).
    """
    segments = [segment for segment in path.split("/") if segment]
    if ".." in segments:
        raise ValueError(f"path traversal ('..') is not allowed in storage path: {path!r}")
    return segments


def _quoted(segments: list[str]) -> str:
    """``segments`` joined by ``/``, each percent-encoded whole, so a URL names exactly that path."""
    return "/".join(quote(segment, safe="") for segment in segments)


def _quoted_branch(settings: GithubStorageSettings) -> str:
    """The configured branch, percent-encoded but for the ``/`` a branch name may hold."""
    return quote(settings.branch, safe="/")


def _join(base: str, path: str) -> str:
    """Join the percent-encoded :func:`_path_segments` of ``path`` onto ``base``."""
    joined = _quoted(_path_segments(path))
    base = base.rstrip("/")
    return f"{base}/{joined}" if joined else base


def _raw_url(settings: GithubStorageSettings, commit: str, path: str) -> str:
    """The raw-host URL for ``path`` at ``commit``, from the configured raw base-URL template."""
    base = settings.raw_base_url.format(username=settings.username, repo=settings.repo, commit=commit)
    return _join(base, path)


def _contents_url(settings: GithubStorageSettings, path: str) -> str:
    """The Contents-API URL for ``path``, from the configured contents base-URL template."""
    base = settings.contents_api_url.format(username=settings.username, repo=settings.repo)
    return _join(base, path)


def _missing_settings(settings: GithubStorageSettings) -> tuple[str, ...]:
    """The repository vars that are unset, ``STORAGE_GITHUB_USERNAME`` then ``STORAGE_GITHUB_REPO``."""
    return tuple(
        env
        for env, value in (("STORAGE_GITHUB_USERNAME", settings.username), ("STORAGE_GITHUB_REPO", settings.repo))
        if not value
    )


def _configured_settings() -> GithubStorageSettings:
    """The cached settings; raises a clear config error when owner/repo is unset.

    The error names the env vars.
    """
    settings = github_storage_settings()
    missing = _missing_settings(settings)
    if missing:
        raise NotConfiguredError(
            f"GitHub storage is not configured: set {' and '.join(missing)} to the target repository."
        )
    return settings


def _auth_headers(settings: GithubStorageSettings) -> dict[str, str]:
    """Authorization header, present only when a token is configured.

    The token is read from the :class:`~pydantic.SecretStr` only here and never logged.
    """
    if settings.token is None:
        return {}
    return {"Authorization": f"Bearer {settings.token.get_secret_value()}"}


def _api_headers(settings: GithubStorageSettings, accept: str = _JSON_FORM) -> dict[str, str]:
    return {
        **_auth_headers(settings),
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _media_type(resp: httpx.Response) -> str:
    """The ``Content-Type`` media type, without its parameters (``; charset=utf-8``)."""
    return resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _raise_for_status(resp: httpx.Response, action: str, path: str, url: str) -> None:
    """Surface an HTTP error loudly; the log names the URL/status/body, never the token."""
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError:
        logger.exception(
            "HTTP error %s %s (%s): status=%s body=%s", action, path, url, resp.status_code, resp.text[:200]
        )
        raise


def _raise_unless_ok(resp: httpx.Response, expected: int, action: str, path: str, url: str) -> None:
    """Raise on any status other than ``expected``: an HTTP error loudly, an unexpected success as a fault."""
    if resp.status_code == expected:
        return
    _raise_for_status(resp, action, path, url)
    raise RuntimeError(f"GitHub answered {resp.status_code} {action} {path!r} at {url}; expected {expected}.")


# Importing this module registers GithubStorage as the active storage provider.
@tai42_app.storage.register_storage
class GithubStorage(Storage):
    """GitHub-backed storage: reads and writes via the Contents API at the branch, ranged reads via the raw host."""

    def missing_settings(self) -> tuple[str, ...]:
        """The repository vars that are unset."""
        return _missing_settings(github_storage_settings())

    async def load(self, path: str) -> str:
        """Read ``path`` as UTF-8 text; a missing object raises ``FileNotFoundError``.

        The raw bytes are strictly decoded, so an object that is not UTF-8 text raises
        ``UnicodeDecodeError`` rather than reading back with substituted characters.
        """
        return (await self.load_bytes(path)).decode("utf-8")

    async def load_bytes(self, path: str) -> bytes:
        """Read every byte of ``path`` through the Contents API raw form; a missing object raises ``FileNotFoundError``.

        A directory answers its JSON listing instead of the raw form, and is not an object.
        """
        settings = _configured_settings()
        url = _contents_url(settings, path)
        async with tai42_app.clients.client_ctx(GithubHttpxClient) as client:
            resp = await self._get_contents(client, settings, path, _RAW_FORM)
            _raise_unless_ok(resp, 200, "loading", path, url)
            media_type = _media_type(resp)
            if media_type == _RAW_FORM:
                return resp.content
            if media_type == _JSON:
                raise FileNotFoundError(f"Object not found: {path}")
            raise RuntimeError(f"GitHub answered an unexpected Content-Type {media_type!r} loading {path!r} at {url}.")

    async def load_object(self, path: str) -> StoredObject:
        """Every byte of ``path`` (as :meth:`load_bytes` reads them) with the content type :meth:`stat` infers."""
        data = await self.load_bytes(path)
        content_type, _ = mimetypes.guess_type(path)
        return StoredObject(data=data, content_type=content_type)

    async def stat(self, path: str) -> ObjectStat:
        """The byte size from the Contents API object form and the path-inferred content type.

        GitHub stores no content type. A missing object, and a directory (not an object),
        raise ``FileNotFoundError``; a file answer without an integer size raises ``RuntimeError``.
        """
        settings = _configured_settings()
        url = _contents_url(settings, path)
        async with tai42_app.clients.client_ctx(GithubHttpxClient) as client:
            resp = await self._get_contents(client, settings, path, _OBJECT_FORM)
            _raise_unless_ok(resp, 200, "reading the size of", path, url)
            data = resp.json()
        if not isinstance(data, dict) or data.get("type") != "file":
            raise FileNotFoundError(f"Object not found: {path}")
        size = data.get("size")
        if type(size) is not int:
            raise RuntimeError(f"GitHub Contents API answered a file without an integer size at {url}.")
        content_type, _ = mimetypes.guess_type(path)
        return ObjectStat(content_type=content_type, size=size)

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        """At most ``length`` bytes of ``path`` from ``start``, read at the branch's current head commit.

        Resolves the head commit, then reads the raw host at that commit with a ``Range``
        header and the identity encoding, since a compressed answer ranges over the encoded
        bytes. ``b""`` for ``length == 0`` (no request) and for a start at or past the end
        (416); ``FileNotFoundError`` for a missing object or a directory (404). An answer
        that ignores the range (200), is still encoded, or runs longer than ``length``
        raises ``RuntimeError``.
        """
        if length == 0:
            return b""
        settings = _configured_settings()
        async with tai42_app.clients.client_ctx(GithubHttpxClient) as client:
            commit = await self._head_commit(client, settings, path)
            url = _raw_url(settings, commit, path)
            headers = {
                **_auth_headers(settings),
                "Accept-Encoding": "identity",
                "Range": f"bytes={start}-{start + length - 1}",
            }
            async with client.stream("GET", url, headers=headers) as resp:
                if resp.status_code == 404:
                    raise FileNotFoundError(f"Object not found: {path}")
                if resp.status_code == 416:
                    return b""
                if resp.status_code == 200:
                    raise RuntimeError(f"GitHub answered 200, the whole object, to a ranged read of {url}.")
                if resp.status_code != 206:
                    await resp.aread()
                    _raise_unless_ok(resp, 206, "loading a range of", path, url)
                encoding = resp.headers.get("content-encoding", "identity").strip().lower()
                if encoding != "identity":
                    raise RuntimeError(
                        f"GitHub answered a {encoding}-encoded range of {url}; the identity encoding was asked."
                    )
                chunks: list[bytes] = []
                received = 0
                async for chunk in resp.aiter_bytes():
                    received += len(chunk)
                    if received > length:
                        raise RuntimeError(f"GitHub answered more than the {byte_count_text(length)} asked of {url}.")
                    chunks.append(chunk)
                return b"".join(chunks)

    async def _get_contents(
        self, client: httpx.AsyncClient, settings: GithubStorageSettings, path: str, accept: str
    ) -> httpx.Response:
        """The Contents API answer for ``path`` at the branch, in the ``accept`` form.

        A 404 raises ``FileNotFoundError`` once the branch answers; a repository or branch
        that does not answer raises its own error.
        """
        resp = await client.get(
            _contents_url(settings, path), headers=_api_headers(settings, accept), params={"ref": settings.branch}
        )
        if resp.status_code == 404:
            await self._head_commit(client, settings, path)
            raise FileNotFoundError(f"Object not found: {path}")
        return resp

    @staticmethod
    async def _head_commit(client: httpx.AsyncClient, settings: GithubStorageSettings, path: str) -> str:
        """The branch's current head commit sha, from the Git refs API."""
        url = settings.ref_api_url.format(
            username=settings.username, repo=settings.repo, branch=_quoted_branch(settings)
        )
        resp = await client.get(url, headers=_api_headers(settings))
        _raise_unless_ok(resp, 200, "resolving the branch head for", path, url)
        data = resp.json()
        target = data.get("object") if isinstance(data, dict) else None
        sha = target.get("sha") if isinstance(target, dict) else None
        if not isinstance(sha, str) or not sha:
            raise RuntimeError(f"GitHub answered no head commit sha for the branch at {url}.")
        return sha

    async def list(self, directory: str | None = None) -> list[str]:
        """Every blob path in the repo, or only those beneath ``directory``, read from that directory's tree.

        A directory is listed through the Git Trees API at ``branch:directory``, so only
        its subtree is read. A directory that does not exist on the branch, or names a
        file, answers ``[]``; the branch itself is confirmed first, so a missing branch
        or repo still raises.
        """
        return [blob.path for blob in await self._blobs(None if directory is None else directory_prefix(directory))]

    async def _blobs(self, prefix: str | None) -> list[_Blob]:
        """Every blob in the repo, or in the directory ``prefix`` names (``"a/b/"``), with its blob sha.

        Uses the recursive Git Trees API (one request) at the branch, or at
        ``branch:directory`` for a ``prefix``, whose paths are relative to the directory
        and are answered with ``prefix`` in front; the ``truncated`` flag is raised on
        loudly rather than acting on a partial listing, and so is a blob entry carrying
        no sha.
        """
        settings = _configured_settings()
        segments = [] if prefix is None else _path_segments(prefix)
        branch = _quoted_branch(settings)
        tree = branch if prefix is None else f"{branch}:{_quoted(segments)}"
        url = settings.trees_api_url.format(username=settings.username, repo=settings.repo, branch=tree)
        async with tai42_app.clients.client_ctx(GithubHttpxClient) as client:
            resp = await client.get(url, headers=_api_headers(settings), params={"recursive": "1"})
            if prefix is not None and resp.status_code in (404, 422):
                # 404: no such path on the branch; 422: the path names a blob, not a tree.
                # A 404 also answers a missing branch or repo, so the branch is resolved
                # first and its own failure raises.
                if resp.status_code == 404:
                    await self._head_commit(client, settings, prefix)
                return []
            _raise_for_status(resp, "listing", prefix or "/", url)
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError(f"Expected a tree object from {url}, got {type(data).__name__}")  # noqa: TRY004 raised type is intentional (invariant/state/validation taxonomy); TypeError would change behaviour
            if data.get("truncated"):
                raise RuntimeError(f"GitHub tree listing was truncated; the tree is too large to list safely: {url}")
            base = "".join(f"{segment}/" for segment in segments)
            blobs: list[_Blob] = []
            for item in data.get("tree", []):
                if not isinstance(item, dict) or item.get("type") != "blob":
                    continue
                path = f"{base}{item['path']}"
                sha = item.get("sha")
                if not isinstance(sha, str) or not sha:
                    raise RuntimeError(f"GitHub tree listing at {url} carries no blob sha for {path}.")
                blobs.append(_Blob(path, sha))
            return blobs

    async def upload(self, path: str, content: str) -> None:
        """Write ``content`` (UTF-8) to ``path`` via the Contents API."""
        await self._put_contents(path, content.encode("utf-8"))

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Write ``data`` to ``path`` via the Contents API; ``content_type`` is unused (GitHub stores none)."""
        # GitHub stores no per-object content-type; content_type is unused.
        await self._put_contents(path, data)

    async def _put_contents(self, path: str, data: bytes) -> None:
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"Refusing to upload {len(data)} bytes to {path!r}: exceeds the conservative "
                f"{MAX_UPLOAD_BYTES}-byte GitHub Contents API upload cap. Store large objects elsewhere."
            )
        settings = _configured_settings()
        async with tai42_app.clients.client_ctx(GithubHttpxClient) as client:
            resp = await commit_in_turn(lambda: self._commit_file(client, settings, path, data))
            # The 422 backstop: an oversize/invalid payload the API itself rejects.
            _raise_for_status(resp, "uploading", path, _contents_url(settings, path))

    async def _commit_file(
        self, client: httpx.AsyncClient, settings: GithubStorageSettings, path: str, data: bytes
    ) -> httpx.Response:
        """GitHub's answer to one commit of ``data`` at ``path``, over the file that stands there now, if any."""
        url = _contents_url(settings, path)
        headers = _api_headers(settings)
        sha: str | None = None
        # A 404 means the object doesn't exist yet (a create); any other
        # failure must surface, not be mistaken for a new object.
        get_resp = await client.get(url, headers=headers, params={"ref": settings.branch})
        if get_resp.status_code == 200:
            existing = get_resp.json()
            if isinstance(existing, list):
                # The Contents API returns an array for a directory: the id names a
                # directory that holds objects and cannot also become a file.
                conflicts = sorted(item["path"] for item in existing if isinstance(item, dict) and "path" in item)
                raise StoragePathConflictError(path, conflicts)
            if isinstance(existing, dict):
                sha = existing.get("sha")
        elif get_resp.status_code == 404:
            await self._refuse_beneath_a_file(client, settings, path)
        else:
            _raise_for_status(get_resp, "resolving for upload", path, url)

        encoded = base64.b64encode(data).decode("ascii")
        payload: dict[str, str] = {"message": f"Update {path}", "content": encoded, "branch": settings.branch}
        if sha:
            payload["sha"] = sha
        return await client.put(url, headers=headers, json=payload)

    @staticmethod
    async def _refuse_beneath_a_file(client: httpx.AsyncClient, settings: GithubStorageSettings, path: str) -> None:
        """Raise :class:`StoragePathConflictError` naming the file ``path`` lies beneath, if any.

        Asks the nearest parent first and ends at the first that exists.
        """
        segments = _path_segments(path)
        for depth in range(len(segments) - 1, 0, -1):
            parent = "/".join(segments[:depth])
            url = _contents_url(settings, parent)
            resp = await client.get(url, headers=_api_headers(settings, _OBJECT_FORM), params={"ref": settings.branch})
            if resp.status_code == 404:
                continue
            _raise_unless_ok(resp, 200, "resolving a parent for upload", parent, url)
            existing = resp.json()
            if isinstance(existing, dict) and existing.get("type") != "dir":
                raise StoragePathConflictError(path, [parent])
            return

    async def delete(self, path: str) -> None:
        """Delete the file at ``path``; a missing object raises ``FileNotFoundError``.

        GitHub answers 404 to a token without the write right too, so a refused delete is
        taken as a missing file only where the file is gone.
        """
        settings = _configured_settings()
        async with tai42_app.clients.client_ctx(GithubHttpxClient) as client:
            resp = await commit_in_turn(lambda: self._commit_delete(client, settings, path))
            if resp.status_code == 404:
                await self._get_contents(client, settings, path, _JSON_FORM)
            _raise_for_status(resp, "deleting", path, _contents_url(settings, path))

    async def _commit_delete(
        self, client: httpx.AsyncClient, settings: GithubStorageSettings, path: str
    ) -> httpx.Response:
        """GitHub's answer to one commit that deletes the file standing at ``path`` now."""
        url = _contents_url(settings, path)
        get_resp = await self._get_contents(client, settings, path, _JSON_FORM)
        _raise_for_status(get_resp, "resolving for delete", path, url)

        data = get_resp.json()
        # The Contents API returns a list for a directory and an object for a
        # file; only a file has a deletable blob sha.
        if not isinstance(data, dict):
            raise FileNotFoundError(f"Object not found: {path}")

        sha = data.get("sha")
        # The delete payload requires the blob sha; a file object without one
        # is an unexpected response, raised on here.
        if not sha:
            raise RuntimeError(f"GitHub Contents API returned no blob sha for {path}; cannot delete it.")

        payload = {"message": f"Delete {path}", "sha": sha, "branch": settings.branch}
        return await client.request("DELETE", url, headers=_api_headers(settings), json=payload)


__all__ = ["GithubStorage"]
