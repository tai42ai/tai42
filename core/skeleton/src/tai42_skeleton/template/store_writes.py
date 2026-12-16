"""Writes and deletes of the template store that keep the render state consistent with it.

Every write evicts the render state of what it replaced, so the next render reads the new
content; every delete first refuses an object a stored object still names.
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager

from tai42_contract.errors import OperationError
from tai42_contract.storage import Storage, assert_not_root
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.template.errors import HolderUnreadableError, PartialDirectoryDeleteError, StoredObjectHeldError

logger = logging.getLogger(__name__)


class StoreWrites:
    """Upload and delete stored objects, evicting what each write made stale.

    ``storage`` returns the active Storage provider, raising when none is registered;
    ``held_by`` answers every holder of a set of stored ids (the composition layer's referee
    gather); ``evict_id`` drops the render state of one id and ``evict_dir`` of everything
    under a directory.
    """

    def __init__(
        self,
        storage: Callable[[], Storage],
        *,
        held_by: Callable[[frozenset[str]], Awaitable[list[ReferenceHolder]]],
        evict_id: Callable[[str], None],
        evict_dir: Callable[[str], None],
    ) -> None:
        """Write through the provider ``storage`` returns, checking deletes against ``held_by``."""
        self._storage = storage
        self._held_by = held_by
        self._evict_id = evict_id
        self._evict_dir = evict_dir

    async def _refuse_held(self, ids: frozenset[str], head: str) -> None:
        """Raise :class:`StoredObjectHeldError` naming every holder of one of ``ids``; nothing held passes.

        A referee's own ``OperationError`` propagates as it is. Any other fault is logged and
        raised as :class:`HolderUnreadableError`, whose text carries only the fault's type.
        """
        try:
            holders = await self._held_by(ids)
        except OperationError:
            raise
        except Exception as exc:
            logger.exception("%s: a holder could not be read", head)
            raise HolderUnreadableError(head, type(exc).__name__) from exc
        if holders:
            raise StoredObjectHeldError(head, holders)

    async def upload_template(self, path: str, content: str) -> None:
        """Store ``content`` at ``path`` and evict its compiled entry.

        The compiled-template cache keys entries by ``path`` and holds them until
        the cache TTL, so the single key is evicted after a successful upload to
        keep renders consistent with storage — the next render recompiles the new
        content.
        """
        await self._storage().upload(path, content)
        self._evict_id(path)

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Store raw ``data`` at ``path`` with ``content_type`` and evict its compiled entry.

        The bytes twin of :meth:`upload_template`. A text-only provider refuses bytes
        that are not UTF-8 with ``UnicodeDecodeError``, which propagates.
        """
        await self._storage().upload_bytes(path, data, content_type)
        self._evict_id(path)

    @staticmethod
    async def _delete_set(storage: Storage, ids: list[str], *, evict: Callable[[], None]) -> None:
        """Delete ``ids`` in one ``storage`` call, an object already absent being deleted already.

        ``evict`` runs on every exit of that call, its failure included.
        """
        try:
            await storage.delete_objects(ids)
        finally:
            evict()

    async def _refuse_held_template(self, path: str) -> None:
        await self._refuse_held(frozenset({path}), head=f"file {path} cannot be deleted")

    async def delete_object(self, path: str, *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored object at ``path`` unless a stored object still names it.

        A held object raises :class:`StoredObjectHeldError` naming its holders and deletes
        nothing; a holder that cannot be read raises :class:`HolderUnreadableError`; a missing
        object raises ``FileNotFoundError``. ``standing`` is entered first: the held check and the
        provider's delete run inside it, so the holders are read while the stored files' records
        are locked and a configuration's write naming the object has committed or waits.
        """
        async with standing:
            await self._refuse_held_template(path)
            await self._storage().delete(path)

    async def delete_objects(self, paths: list[str], *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored objects at ``paths`` unless a stored object still names one of them.

        ``standing`` is entered first and every path's held check runs inside it, as
        :meth:`delete_object` runs it, before anything is deleted: the first held path raises
        :class:`StoredObjectHeldError` naming its holders, deleting and evicting nothing. The set
        is deleted in one provider call (``Storage.delete_objects``), an object already absent
        being deleted already; each path's compiled entry is evicted on every exit of that call,
        before ``standing`` exits. Every path is evicted though an eviction raises; the evictions'
        failures are raised together as one :class:`ExceptionGroup`.
        """
        async with standing:
            for path in paths:
                await self._refuse_held_template(path)

            def evict_each() -> None:
                failures: list[Exception] = []
                for path in paths:
                    try:
                        self._evict_id(path)
                    except Exception as exc:
                        failures.append(exc)
                if failures:
                    raise ExceptionGroup("evicting the deleted objects' compiled entries failed", failures)

            await self._delete_set(self._storage(), paths, evict=evict_each)

    async def delete_template(self, path: str, *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored template at ``path`` and evict its compiled entry.

        ``standing`` is entered first and the held check runs inside it, as :meth:`delete_object`
        runs it; a held template is refused as that refuses it. The entry is evicted on every exit
        past the held check — the delete, the absent no-op, the provider's failure — before
        ``standing`` exits. Idempotent: an already-absent template is a no-op that still completes
        ``standing``'s body. This is the one seam every backend flows through, so the backends'
        ``FileNotFoundError`` for a missing object is mapped to the documented no-op here rather
        than in each backend.
        """
        async with standing:
            await self._refuse_held_template(path)
            try:
                await self._storage().delete(path)
            except FileNotFoundError:
                logger.info("delete_template: %s already absent; delete is a no-op", path)
            finally:
                # The compiled cache keeps an entry per path until its TTL; only the deleted
                # key is evicted, other templates stay cached.
                self._evict_id(path)

    async def delete_template_dir(
        self, path: str, ids: list[str], *, standing: AbstractAsyncContextManager[object]
    ) -> None:
        """Delete the stored objects ``ids`` under ``path/`` and evict every compiled entry under it.

        A ``path`` naming the store root raises ``ValueError`` before any read. Refused with
        :class:`StoredObjectHeldError`, deleting and evicting nothing, when a stored object names
        any of ``ids``. ``standing`` is entered first and the held check runs inside it, as
        :meth:`delete_object` runs it. The set is deleted in one provider call
        (``Storage.delete_objects``), an object already absent being deleted already. Eviction runs
        on every exit past the held check, before ``standing`` exits: a failure of that call is
        raised as :class:`PartialDirectoryDeleteError` with the provider's failure as its cause, the
        render state under the directory already evicted.
        """
        assert_not_root(path)
        async with standing:
            await self._refuse_held(frozenset(ids), head=f"directory '{path}' cannot be deleted")
            storage = self._storage()
            try:
                # A failed set delete may have deleted some of ``ids``: the whole prefix is
                # evicted whatever the outcome, and only keys under it.
                await self._delete_set(storage, ids, evict=lambda: self._evict_dir(path))
            except Exception as exc:
                raise PartialDirectoryDeleteError(path, exc) from exc
