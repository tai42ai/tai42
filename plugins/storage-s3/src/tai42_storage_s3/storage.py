"""S3 ``Storage`` backend over an S3 bucket.

S3 stores bytes and content-types natively; ``stat`` reports the stored
``ContentType`` and ``ContentLength`` and maps a missing object to
``FileNotFoundError``, a missing bucket staying its own error; a key the store refuses is a
``ValueError`` naming it; ``load_object`` answers the bytes with the stored ``ContentType``
from one ``get_object``; ``load_range`` reads a byte range with a ranged ``get_object``;
``list`` of a directory pages only the keys under its prefix; ``delete_objects`` deletes a
set of keys with one ``delete_objects`` request per 1000.
"""

from __future__ import annotations

import logging
import mimetypes
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Final

from botocore.exceptions import ClientError
from tai42_contract.app import tai42_app
from tai42_contract.storage import (
    ObjectStat,
    Storage,
    StoragePathConflictError,
    StoredObject,
    directory_prefix,
)
from tai42_kit.settings import NotConfiguredError

from tai42_storage_s3.client import S3Client
from tai42_storage_s3.settings import s3_settings

logger = logging.getLogger(__name__)

_BUCKET_VAR: Final = "STORAGE_S3_BUCKET"

# S3 error codes for a missing key across get/head operations.
_NOT_FOUND_CODES = frozenset({"NoSuchKey", "404", "NotFound"})

# The code of a HEAD refused with a 400: its answer has no body, so it carries no reason.
_BARE_BAD_REQUEST_CODE: Final = "400"

# The codes that refuse the key itself: S3's for a key over 1024 bytes, MinIO's for a name in it over 255.
_REFUSED_KEY_CODES: Final = frozenset({"KeyTooLongError", "XMinioInvalidObjectName"})

# S3's error code for a range whose start is at or past the object's end.
_INVALID_RANGE_CODE: Final = "InvalidRange"

# S3 rejects a single ``delete_objects`` request carrying more than 1000 keys.
_DELETE_BATCH_SIZE = 1000

# The type of a UTF-8 text body; a caller wanting another type passes it to ``upload_bytes``.
_TEXT_CONTENT_TYPE: Final = "text/plain; charset=utf-8"


def _error_code(error: ClientError) -> str | None:
    return error.response.get("Error", {}).get("Code")


def _is_not_found(error: ClientError) -> bool:
    return _error_code(error) in _NOT_FOUND_CODES


@contextmanager
def _refused_key_named(path: str) -> Iterator[None]:
    """Raise ``ValueError`` naming ``path`` and the store's reason where the store refuses the key itself."""
    try:
        yield
    except ClientError as e:
        if _error_code(e) not in _REFUSED_KEY_CODES:
            raise
        raise ValueError(f"The store refuses the key {path!r}: {e.response['Error'].get('Message')}") from e


async def _head(client: Any, bucket: str, key: str) -> dict[str, Any] | None:
    """The ``head_object`` answer for ``key``, or ``None`` on a 404, which a missing bucket answers too.

    A bare 400 carries no reason, so the key is asked again with ``get_object``, whose refusal does.
    """
    try:
        answer: dict[str, Any] = await client.head_object(Bucket=bucket, Key=key)
    except ClientError as e:
        if _is_not_found(e):
            return None
        if _error_code(e) == _BARE_BAD_REQUEST_CODE:
            resp = await client.get_object(Bucket=bucket, Key=key)
            async with resp["Body"]:
                pass
        raise
    return answer


async def _head_stored(client: Any, bucket: str, path: str) -> dict[str, Any]:
    """The ``head_object`` answer for ``path``; ``FileNotFoundError`` where the bucket answers and holds no such key."""
    answer = await _head(client, bucket, path)
    if answer is None:
        await client.head_bucket(Bucket=bucket)
        raise FileNotFoundError(f"Object not found: {path}")
    return answer


def _ancestor_keys(path: str) -> list[str]:
    """The ancestor id prefixes of ``path`` — ``"a/b/c"`` -> ``["a", "a/b"]``.

    Each names an id that, if stored as a file, would sit where ``path`` needs a
    directory, so an upload of ``path`` beneath it is a collision.
    """
    segments = [s for s in path.split("/") if s]
    return ["/".join(segments[:i]) for i in range(1, len(segments))]


async def _list_keys(client: Any, bucket: str, prefix: str | None) -> list[str]:
    """Every object key in ``bucket``, or only those starting with ``prefix``, read page by page.

    A key ending in ``/`` is a console's folder marker, not an object, and is left out.
    """
    paginator = client.get_paginator("list_objects_v2")
    page_kwargs: dict[str, str] = {"Bucket": bucket}
    if prefix is not None:
        page_kwargs["Prefix"] = prefix
    keys: list[str] = []
    async for page in paginator.paginate(**page_kwargs):
        keys.extend(obj["Key"] for obj in page.get("Contents", []) if not obj["Key"].endswith("/"))
    return keys


def _bucket() -> str:
    """The configured target bucket; raises a clear config error when unset."""
    bucket = s3_settings().bucket
    if not bucket:
        raise NotConfiguredError(f"S3 storage is not configured: set {_BUCKET_VAR} to the target bucket.")
    return bucket


def _checksum_kwargs() -> dict[str, str]:
    """Send the configured ``ChecksumAlgorithm`` on ``delete_objects`` only.

    delete_objects is the one write the S3 API requires a request-body checksum on; botocore
    defaults it to CRC32, and an S3-compatible store that refuses CRC32 rejects the delete, so a
    set ``checksum_algorithm`` is forwarded to give the store one it accepts (empty when unset,
    leaving botocore's default so AWS S3 is unchanged). ``put_object`` does not carry this — its
    checksum is optional and governed by ``request_checksum_calculation`` — so an explicit
    algorithm (which switches botocore to aws-chunked streaming) is never forced on an upload.
    """
    algorithm = s3_settings().checksum_algorithm
    return {"ChecksumAlgorithm": algorithm} if algorithm else {}


# Importing this module registers S3Storage as the app's storage provider.
@tai42_app.storage.register_storage
class S3Storage(Storage):
    """S3-backed :class:`Storage` provider — objects are flat keys in the configured bucket."""

    def missing_settings(self) -> tuple[str, ...]:
        """``STORAGE_S3_BUCKET`` while the bucket is unset."""
        return () if s3_settings().bucket else (_BUCKET_VAR,)

    async def load(self, path: str) -> str:
        """Load ``path`` as UTF-8 text, raising ``FileNotFoundError`` when absent."""
        return (await self.load_bytes(path)).decode("utf-8")

    async def load_bytes(self, path: str) -> bytes:
        """Load ``path``'s raw bytes, raising ``FileNotFoundError`` when absent."""
        return (await self.load_object(path)).data

    async def load_object(self, path: str) -> StoredObject:
        """The raw bytes and the stored ``ContentType`` of ``path`` in one ``get_object``.

        Raises ``FileNotFoundError`` when the object does not exist.
        """
        bucket = _bucket()
        async with tai42_app.clients.client_ctx(S3Client) as client:
            try:
                with _refused_key_named(path):
                    resp = await client.get_object(Bucket=bucket, Key=path)
            except ClientError as e:
                if _is_not_found(e):
                    raise FileNotFoundError(f"Object not found: {path}") from e
                raise
            async with resp["Body"] as stream:
                data: bytes = await stream.read()
            return StoredObject(data=data, content_type=resp.get("ContentType"))

    async def list(self, directory: str | None = None) -> list[str]:
        """Every object key in the bucket, or only those beneath ``directory``, listed by its key prefix."""
        prefix = None if directory is None else directory_prefix(directory)
        bucket = _bucket()
        async with tai42_app.clients.client_ctx(S3Client) as client:
            return await _list_keys(client, bucket, prefix)

    async def upload(self, path: str, content: str) -> None:
        """Upload ``content`` as UTF-8 text at ``path``."""
        await self.upload_bytes(path, content.encode("utf-8"), content_type=_TEXT_CONTENT_TYPE)

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Upload ``data`` at ``path``, refusing a flat-key-space collision.

        Without a ``content_type`` the object is stored with the type its name gives, if any.
        """
        bucket = _bucket()
        # put_object does not require a request-body checksum (the S3 API marks it optional), and
        # forcing an explicit ChecksumAlgorithm makes botocore stream a trailing checksum with
        # aws-chunked transfer encoding, which not every S3-compatible store implements. The
        # optional upload checksum is left to the client's request_checksum_calculation config.
        put_kwargs: dict[str, Any] = {"Bucket": bucket, "Key": path, "Body": data}
        if content_type is None:
            content_type, _ = mimetypes.guess_type(path)
        if content_type is not None:
            put_kwargs["ContentType"] = content_type
        async with tai42_app.clients.client_ctx(S3Client) as client:
            with _refused_key_named(path):
                await self._assert_no_path_conflict(client, bucket, path)
                await client.put_object(**put_kwargs)
        logger.info("Uploaded object to %s", path)

    @staticmethod
    async def _assert_no_path_conflict(client: Any, bucket: str, path: str) -> None:
        """Refuse an upload whose ``path`` collides with the flat key space.

        Flat keys let ``a/b`` and ``a/b/c`` coexist silently, so one id ends up
        both a file and a directory. This refuses ``path`` when keys already live
        under its ``path + "/"`` prefix (``path`` would be a directory too) and when
        an ancestor id is itself a stored key (``path`` would be nested under a
        file), naming the conflicting ids.
        """
        under = await _list_keys(client, bucket, f"{path}/")
        if under:
            raise StoragePathConflictError(path, sorted(under))
        for ancestor in _ancestor_keys(path):
            if await _head(client, bucket, ancestor) is not None:
                raise StoragePathConflictError(path, [ancestor])

    async def delete(self, path: str) -> None:
        """Delete the object at ``path``, raising ``FileNotFoundError`` when absent."""
        bucket = _bucket()
        async with tai42_app.clients.client_ctx(S3Client) as client:
            # delete_object is silent on a missing key; confirm existence first
            # to honor the FileNotFoundError contract.
            with _refused_key_named(path):
                await _head_stored(client, bucket, path)
            await client.delete_object(Bucket=bucket, Key=path)
        logger.info("Deleted object %s", path)

    async def delete_objects(self, paths: Sequence[str]) -> None:
        """Delete every key of ``paths`` with ``delete_objects``, 1000 keys a request.

        S3 answers an absent key as deleted, so no key is checked first; an empty ``paths``
        sends nothing. A response naming ``Errors`` raises ``RuntimeError`` with those keys.
        """
        if not paths:
            return
        bucket = _bucket()
        keys = [{"Key": path} for path in paths]
        async with tai42_app.clients.client_ctx(S3Client) as client:
            for start in range(0, len(keys), _DELETE_BATCH_SIZE):
                chunk = keys[start : start + _DELETE_BATCH_SIZE]
                resp = await client.delete_objects(Bucket=bucket, Delete={"Objects": chunk}, **_checksum_kwargs())
                errors = resp.get("Errors", [])
                if errors:
                    raise RuntimeError(f"Failed to delete some objects: {errors}")
        logger.info("Deleted %d objects", len(keys))

    async def stat(self, path: str) -> ObjectStat:
        """The :class:`ObjectStat` for ``path``, raising ``FileNotFoundError`` when absent."""
        bucket = _bucket()
        async with tai42_app.clients.client_ctx(S3Client) as client:
            with _refused_key_named(path):
                resp = await _head_stored(client, bucket, path)
            return ObjectStat(content_type=resp.get("ContentType"), size=resp["ContentLength"])

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        """At most ``length`` bytes of ``path`` from ``start`` via a ranged ``get_object``.

        ``b""`` for ``length == 0`` (no call) and for a start at or past the end;
        ``FileNotFoundError`` when absent.
        """
        if length == 0:
            return b""
        bucket = _bucket()
        async with tai42_app.clients.client_ctx(S3Client) as client:
            try:
                with _refused_key_named(path):
                    resp = await client.get_object(Bucket=bucket, Key=path, Range=f"bytes={start}-{start + length - 1}")
            except ClientError as e:
                if _is_not_found(e):
                    raise FileNotFoundError(f"Object not found: {path}") from e
                if _error_code(e) == _INVALID_RANGE_CODE:
                    return b""
                raise
            async with resp["Body"] as stream:
                data: bytes = await stream.read()
                return data
