"""Async local-filesystem driver: raw file I/O rooted at a base path.

Every path is resolved under ``root`` and rejected if it escapes the boundary or lies in the
store's own directory of partial uploads. A write lands whole: its bytes go to a new file in
that directory, which then replaces the object in one rename, so a reader of the object sees it
as it stood or the new one entire. A path that names no regular file names no object.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import aiofiles
from tai42_contract.storage import StoragePathConflictError, directory_prefix

logger = logging.getLogger(__name__)

#: The store's own directory under the root, holding each upload until it replaces its object whole.
PARTIAL_UPLOADS_DIRECTORY: Final = ".tai42-storage-local-partial"

#: A system call found no directory where its path needs one: an entry on the way that is a file
#: or any other non-directory, or a symbolic link the kernel cannot follow.
_NO_DIRECTORY_ON_THE_WAY: Final = (errno.ENOTDIR, errno.ELOOP)


@contextmanager
def _too_long_refused(path: str) -> Iterator[None]:
    """Raise ``ValueError`` naming ``path`` where the filesystem takes no name that long, never with the host path."""
    try:
        yield
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        raise ValueError(f"Path {path} is too long for the filesystem of the storage root") from exc


@contextmanager
def _missing_unless_object(path: str) -> Iterator[None]:
    """Raise ``FileNotFoundError`` naming ``path`` where the filesystem finds no file there.

    Nothing there, a directory, a path under a file and a link the kernel cannot follow all
    answer so, never with the host path. A path too long for the filesystem is a ``ValueError``.
    """
    try:
        with _too_long_refused(path):
            yield
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.EISDIR, *_NO_DIRECTORY_ON_THE_WAY):
            raise
        raise FileNotFoundError(f"Object not found: {path}") from exc


class AsyncLocalDriver:
    """Async local-filesystem storage driver rooted at a base path, refusing any escape."""

    def __init__(self, root_path: str, create_dirs: bool):
        """Bind the driver to ``root_path``; ``create_dirs`` says who makes the directories a key needs.

        Set, the store makes missing parent directories on write and removes the ones a delete
        empties. Off, the store makes and removes no directory a key needs: every such directory is
        the operator's to make. The store's own directory of partial uploads is its own either way.
        """
        self.root_path = root_path
        self.create_dirs = create_dirs

    def _prepare_write_target(self, path: str) -> Path:
        """Resolve ``path`` for writing: the root a directory, every parent a directory, the id free to hold a file.

        Files and directories share one id space: an id that still names a directory holding
        entries cannot become a file, and an id beneath an id held as a file or any other
        non-directory cannot be made; either raises :class:`StoragePathConflictError` naming the
        stored ids in the way. An id naming an empty leftover directory tree has that tree
        removed. Missing parents are made where ``create_dirs`` is set. A path too long for the
        filesystem raises ``ValueError`` naming it. Each pass reads every entry by itself and runs
        again only where one of its system calls contradicts an earlier one of the same pass, so a
        pass over a tree no other actor changes always ends.
        """
        root, target = self._resolve(path)
        if target == root:
            raise ValueError(f"Refusing to remove the storage root (path resolves to it): {path}")
        while True:
            self._root_stands(root)
            with _too_long_refused(path):
                if self._parents_stand(root, target, path) and self._target_id_free(root, target, path):
                    return target

    def _root_stands(self, root: Path) -> None:
        """Refuse a root that is no directory, making a missing one where ``create_dirs`` is set.

        Either refusal is the store's configuration: ``RuntimeError``, naming no host path.
        """
        cause: OSError | None = None
        try:
            if stat.S_ISDIR(os.stat(root).st_mode):
                return
        except FileNotFoundError as exc:
            if not self.create_dirs:
                raise RuntimeError("the storage root does not exist and the store does not create directories") from exc
            try:
                os.makedirs(root, exist_ok=True)
            except OSError as made:
                if made.errno not in (errno.EEXIST, *_NO_DIRECTORY_ON_THE_WAY):
                    raise
                cause = made
            else:
                return
        except OSError as exc:
            if exc.errno not in _NO_DIRECTORY_ON_THE_WAY:
                raise
            cause = exc
        raise RuntimeError("the storage root is not a directory") from cause

    def _parents_stand(self, root: Path, target: Path, path: str) -> bool:
        """``True`` once every parent of ``target`` below ``root`` is a directory; ``False`` where the tree changed.

        A parent that is a file or any other non-directory is the id in the way:
        :class:`StoragePathConflictError` naming it. A missing parent is made where ``create_dirs``
        is set; otherwise ``ValueError`` naming ``path``.
        """
        parent = target.parent
        if parent == root:
            return True
        try:
            info = os.stat(parent)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, *_NO_DIRECTORY_ON_THE_WAY):
                raise
        else:
            if stat.S_ISDIR(info.st_mode):
                return True
            raise StoragePathConflictError(path, [parent.relative_to(root).as_posix()])
        return self._ancestors_stand(root, parent, path)

    def _ancestors_stand(self, root: Path, parent: Path, path: str) -> bool:
        """Read each ancestor from below ``root`` down to ``parent`` by itself, making the missing ones.

        ``True`` once all are directories; ``False`` where the tree changed. The first that is no
        directory is the id in the way: :class:`StoragePathConflictError` naming it.
        """
        relative = parent.relative_to(root).parts
        for depth in range(1, len(relative) + 1):
            ancestor = root.joinpath(*relative[:depth])
            try:
                info = os.lstat(ancestor)
            except FileNotFoundError as exc:
                if not self._make_missing_parent(ancestor, path, exc):
                    return False
                continue
            except OSError as exc:
                if exc.errno not in _NO_DIRECTORY_ON_THE_WAY:
                    raise
                # An ancestor read as a directory a step ago is no directory now.
                return False
            if not stat.S_ISDIR(info.st_mode):
                raise StoragePathConflictError(path, [ancestor.relative_to(root).as_posix()])
        return True

    def _make_missing_parent(self, ancestor: Path, path: str, missing: FileNotFoundError) -> bool:
        """Make the parent ``ancestor`` read as missing; ``False`` where the tree changed since the read.

        Refused with ``ValueError`` naming ``path`` where ``create_dirs`` is not set.
        """
        if not self.create_dirs:
            raise ValueError(
                f"No directory for {path}: a parent is missing and the store does not create directories"
            ) from missing
        try:
            os.mkdir(ancestor)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOENT, *_NO_DIRECTORY_ON_THE_WAY):
                raise
            # Made, removed or replaced by another actor since the read.
            return False
        return True

    def _target_id_free(self, root: Path, target: Path, path: str) -> bool:
        """``True`` once nothing or a replaceable non-directory stands at ``target``; ``False`` where the tree changed.

        A directory there is removed where its tree holds only directories; one holding any other
        entry raises :class:`StoragePathConflictError` naming those entries.
        """
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            return True
        except OSError as exc:
            if exc.errno not in _NO_DIRECTORY_ON_THE_WAY:
                raise
            return False
        if not stat.S_ISDIR(info.st_mode):
            return True
        try:
            directories, in_the_way = self._scan_directory_tree(root, target)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, *_NO_DIRECTORY_ON_THE_WAY):
                raise
            return False
        if in_the_way:
            raise StoragePathConflictError(path, sorted(in_the_way))
        return self._remove_empty_directory_tree(target, directories)

    @staticmethod
    def _scan_directory_tree(root: Path, top: Path) -> tuple[list[Path], list[str]]:
        """The directories under ``top``, each listed after its parent, and the store ids of every other entry there.

        An entry is a directory by its own type alone: a link to a directory is an entry in the way.
        """
        directories: list[Path] = []
        in_the_way: list[str] = []
        pending = [top]
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path))
                        pending.append(Path(entry.path))
                    else:
                        in_the_way.append(Path(entry.path).relative_to(root).as_posix())
        return directories, in_the_way

    @staticmethod
    def _remove_empty_directory_tree(top: Path, directories: list[Path]) -> bool:
        """Remove ``directories``, then ``top``, every child before its parent; ``False`` where the tree changed.

        ``rmdir`` only: it refuses a directory that is not empty, so an entry racing in survives.
        """
        for directory in (*reversed(directories), top):
            try:
                os.rmdir(directory)
            except FileNotFoundError:
                # Already removed by another writer of this id.
                continue
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, *_NO_DIRECTORY_ON_THE_WAY):
                    return False
                raise
        return True

    def _resolve(self, path: str) -> tuple[Path, Path]:
        root = Path(self.root_path).resolve()
        full_path = (root / path).resolve()
        # Boundary check, not a string prefix, so a sibling path can't escape the root.
        if not full_path.is_relative_to(root):
            raise ValueError(f"Path {path} is outside the storage root")
        if full_path.is_relative_to(root / PARTIAL_UPLOADS_DIRECTORY):
            raise ValueError(f"Path {path} is in the storage's own directory of partial uploads")
        return root, full_path

    def _object_at(self, path: str) -> tuple[Path, Path, int]:
        """The root, the resolved path and the byte size of the regular file ``path`` names.

        Anything else there — nothing, a directory, a path under a file, a device — is no object:
        ``FileNotFoundError`` naming ``path``.
        """
        root, target = self._resolve(path)
        with _missing_unless_object(path):
            info = os.stat(target)
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError(f"Object not found: {path}")
        return root, target, info.st_size

    def _new_partial_path(self) -> Path:
        """A fresh path in the store's own directory of partial uploads, the directory made on first use."""
        directory = Path(self.root_path).resolve() / PARTIAL_UPLOADS_DIRECTORY
        directory.mkdir(exist_ok=True)
        return directory / uuid.uuid4().hex

    def _place(self, path: str, partial: Path, target: Path) -> None:
        """Rename ``partial`` over ``target``, preparing the target again where the tree is no longer as prepared."""
        while True:
            try:
                os.replace(partial, target)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.EISDIR, *_NO_DIRECTORY_ON_THE_WAY) or not partial.exists():
                    raise
            else:
                return
            # Each retry follows a change of the tree under the write: its parent removed or no
            # longer a directory, or its target now a directory.
            target = self._prepare_write_target(path)

    async def _write_whole(self, path: str, data: bytes) -> None:
        """Write ``data`` as the object at ``path``, replacing any object there in one rename.

        Where the tree changes under the write, the placement prepares again. A write that fails
        before its rename leaves the object as it stood; a cancel that reaches the write after the
        rename ran leaves the new object entire. Either way the partial file is removed and the error
        raised; a failure to remove it raises in its place, from the write's error.
        """

        def _prepare() -> tuple[Path, Path]:
            return self._prepare_write_target(path), self._new_partial_path()

        target, partial = await asyncio.to_thread(_prepare)
        try:
            async with aiofiles.open(partial, mode="xb") as f:
                await f.write(data)
            await asyncio.to_thread(self._place, path, partial, target)
        except BaseException as exc:
            # Removed on the loop, so a cancelled write still removes it; absent once the rename
            # moved it, or where its open failed.
            try:
                partial.unlink(missing_ok=True)
            except OSError as removal_error:
                raise removal_error from exc
            raise

    @staticmethod
    def _prune_empty_parents(root: Path, target: Path) -> None:
        """Remove now-empty directories from ``target``'s parent up to the store root, never the root.

        They are the store's own scaffolding, made where ``create_dirs`` is set.
        """
        for parent in target.parents:
            if parent == root:
                break
            try:
                parent.rmdir()
            except OSError:
                # A non-empty parent (or one already gone) stops the climb.
                break

    async def read_file(self, path: str) -> str:
        """Read the UTF-8 text file at ``path``; an id that is not a regular file is not found."""

        def _read() -> str:
            _, target, _ = self._object_at(path)
            with _missing_unless_object(path), open(target, encoding="utf-8") as f:
                return f.read()

        return await asyncio.to_thread(_read)

    async def write_file(self, path: str, content: str) -> None:
        """Write ``content`` as UTF-8 text to ``path``, resolving id collisions."""
        await self._write_whole(path, content.encode("utf-8"))

    async def read_bytes(self, path: str) -> bytes:
        """Read the raw bytes of the file at ``path``; an id that is not a regular file is not found."""

        def _read() -> bytes:
            _, target, _ = self._object_at(path)
            with _missing_unless_object(path), open(target, "rb") as f:
                return f.read()

        return await asyncio.to_thread(_read)

    async def stat_size(self, path: str) -> int:
        """The byte size of the file at ``path``."""
        _, _, size = await asyncio.to_thread(self._object_at, path)
        return size

    async def read_range(self, path: str, start: int, length: int) -> bytes:
        """At most ``length`` bytes of the file at ``path`` from byte ``start``; ``b""`` past the end."""

        def _read() -> bytes:
            _, target, _ = self._object_at(path)
            with _missing_unless_object(path), open(target, "rb") as f:
                f.seek(start)
                return f.read(length)

        return await asyncio.to_thread(_read)

    async def write_bytes(self, path: str, data: bytes) -> None:
        """Write ``data`` bytes to ``path``, resolving id collisions."""
        await self._write_whole(path, data)

    async def delete_file(self, path: str) -> None:
        """Delete the file at ``path``; where the store makes directories, prune the parents the delete empties."""

        def _remove() -> None:
            root, target, _ = self._object_at(path)
            with _missing_unless_object(path):
                target.unlink()
            if self.create_dirs:
                self._prune_empty_parents(root, target)

        await asyncio.to_thread(_remove)

    async def list_recursive(self, directory: str | None = None) -> list[str]:
        """List every stored file as root-relative paths, or only those beneath ``directory``.

        A ``directory`` is resolved under the root first (an escape or a path resolving
        to the root itself raises ``ValueError``) and only its subtree is walked; a
        directory that does not exist, or names a file, holds no objects and answers ``[]``,
        and so does one removed during the walk. A directory that cannot be read raises its
        error, and a ``directory`` too long for the filesystem ``ValueError``.
        """

        def _raise_unless_gone(error: OSError) -> None:
            if error.errno not in (errno.ENOENT, *_NO_DIRECTORY_ON_THE_WAY):
                raise error

        def _walk() -> list[str]:
            root = Path(self.root_path).resolve()
            if directory is None:
                start = root
                stands = start.is_dir()
            else:
                root, start = self._resolve(directory_prefix(directory).rstrip("/"))
                if start == root:
                    raise ValueError(f"Directory {directory} resolves to the storage root")
                with _too_long_refused(directory):
                    stands = start.is_dir()
            results: list[str] = []
            if not stands:
                return results
            for dirpath, dirnames, files in os.walk(start, onerror=_raise_unless_gone):
                if Path(dirpath) == root and PARTIAL_UPLOADS_DIRECTORY in dirnames:
                    dirnames.remove(PARTIAL_UPLOADS_DIRECTORY)
                for file in files:
                    full_path = Path(dirpath) / file
                    rel_path = full_path.relative_to(root)
                    results.append(rel_path.as_posix())
            return results

        return await asyncio.to_thread(_walk)
