"""Writes and deletes of the template store that keep the render state consistent with it.

Every write first refuses content a stored object that uses the written id does not accept, then
evicts the render state of what it replaced, so the next render reads the new content; every
delete first refuses an object a holder still names, directly or through a held text that
includes, extends or imports it at any depth. Both checks read the holders' stored records
under the holder fault mapping (:meth:`StoreWrites._gathered`) and everything else outside it, so
a fault there propagates as itself.
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from tai42_contract.errors import OperationError
from tai42_contract.storage import Storage, assert_not_root
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.template.errors import (
    HoldersRefusalError,
    HolderUnreadableError,
    PartialDirectoryDeleteError,
    StoredObjectHeldError,
    StoredTextRefusedError,
)

logger = logging.getLogger(__name__)

#: A write's judgment, read from the store against the holder records read before it: the holders that refuse.
type WriteJudgment = Callable[[], Awaitable[list[ReferenceHolder]]]

#: The holders that hold each of a set of stored ids through the store, keyed by id; an id none holds is left out.
type HeldThroughStore = Callable[[frozenset[str]], Awaitable[dict[str, list[ReferenceHolder]]]]


def _file_delete_head(path: str) -> str:
    return f"file {path} cannot be deleted"


@dataclass(frozen=True)
class _Holds:
    """One read of what holds a set of stored ids, judged for any part of the set.

    ``held`` is every held stored id with its holders; ``reaching`` the held ids that reach each id
    of the set through the texts the walk read; ``through_store`` the holders through the store of each id
    of the set.
    """

    held: dict[str, list[ReferenceHolder]]
    reaching: dict[str, frozenset[str]]
    through_store: dict[str, list[ReferenceHolder]]

    def of(self, ids: frozenset[str]) -> list[ReferenceHolder]:
        """Each holder a delete of one of ``ids``, a part of the set read, breaks.

        The holders in ``held`` of one of them or of a held text reaching one, each once and in
        ``held``'s order; then each id's holders through the store, in id order.
        """
        reaching = frozenset().union(*(self.reaching.get(id_, frozenset()) for id_ in ids))
        return [
            holder for root, holders in self.held.items() if root in ids or root in reaching for holder in holders
        ] + [holder for id_ in sorted(ids) for holder in self.through_store.get(id_, [])]


class StoreWrites:
    """Upload and delete stored objects, evicting what each write made stale.

    ``storage`` returns the active Storage provider, raising when none is registered;
    ``held_templates`` answers every held stored id with its holders (the composition layer's
    referee gather); ``roots_reaching_each`` answers, for each of a set of ids, which of a set of
    stored texts include, extend or import it at any depth, never reading the ids of a third set,
    those a check judges first; ``held_through_store`` answers the
    holders that hold each of a set of ids through the store; ``write_referee`` reads the records of the holders of a
    stored id and answers the :data:`WriteJudgment` of a new content for it (the composition
    layer's write referee); ``evict_id`` drops the render state of one id and ``evict_dir`` of
    everything under a directory. ``held_templates`` and ``write_referee`` read the holders' stored
    records and run under the holder fault mapping; ``roots_reaching_each``, ``held_through_store`` and
    the judgment run outside it.
    """

    def __init__(
        self,
        storage: Callable[[], Storage],
        *,
        held_templates: Callable[[], Awaitable[dict[str, list[ReferenceHolder]]]],
        roots_reaching_each: Callable[
            [frozenset[str], frozenset[str], frozenset[str]], Awaitable[dict[str, frozenset[str]]]
        ],
        held_through_store: HeldThroughStore,
        write_referee: Callable[[str, str | bytes], Awaitable[WriteJudgment]],
        evict_id: Callable[[str], None],
        evict_dir: Callable[[str], None],
    ) -> None:
        """Write through the provider ``storage`` returns.

        A write is checked against ``write_referee``'s judgment; a delete against ``held_templates``,
        walked forward from the held ids through ``roots_reaching_each``, and against ``held_through_store``.
        """
        self._storage = storage
        self._held_templates = held_templates
        self._roots_reaching_each = roots_reaching_each
        self._held_through_store = held_through_store
        self._write_referee = write_referee
        self._evict_id = evict_id
        self._evict_dir = evict_dir

    @staticmethod
    async def _gathered[T](gather: Awaitable[T], head: str) -> T:
        """What ``gather`` answers from the holders' records.

        An ``OperationError`` propagates as it is: a referee's own, and the registry's
        :class:`~tai42_skeleton.template.errors.StoredFileHoldUnreadableError`
        in a process no start armed to read the holders. Any other fault is logged and raised as
        :class:`HolderUnreadableError`, whose text carries only the fault's type.
        """
        try:
            return await gather
        except OperationError:
            raise
        except Exception as exc:
            logger.exception("%s: a holder could not be read", head)
            raise HolderUnreadableError(head, type(exc).__name__) from exc

    @staticmethod
    def _refuse(holders: list[ReferenceHolder], head: str, refusal: type[HoldersRefusalError]) -> None:
        """Raise ``refusal`` naming ``holders``; no holder passes."""
        if holders:
            raise refusal(head, holders)

    async def _holds(self, ids: frozenset[str], head: str, judged_first: frozenset[str]) -> _Holds:
        """What holds ``ids``, read once, for a check that judges ``judged_first`` before any other id.

        The walk starts from every held id and never reads an id of ``judged_first``, as a root or as a
        text another root reaches: one of those is judged before any id its text could link, so its
        text changes no answer. The holders' records are
        read under their fault mapping, ``head`` naming the refused change; the held texts, what they
        include and the holders through the store are read after them and outside it, so a store fault
        propagates as itself.
        """
        held = await self._gathered(self._held_templates(), head)
        reaching = await self._roots_reaching_each(frozenset(held), ids, judged_first)
        return _Holds(held, reaching, await self._held_through_store(ids))

    async def _refuse_held(self, ids: frozenset[str], head: str) -> None:
        """Raise :class:`StoredObjectHeldError` under ``head`` naming every holder of ``ids``; nothing held passes."""
        self._refuse((await self._holds(ids, head, ids)).of(ids), head, StoredObjectHeldError)

    async def _refuse_write(self, path: str, content: str | bytes) -> None:
        """Raise :class:`StoredTextRefusedError` naming every holder of ``path`` that refuses ``content``.

        The holders' records are read under their fault mapping; the judgment reads the store after
        them and outside it, so a store fault propagates as itself.
        """
        head = f"stored text '{path}' cannot be written"
        judgment = await self._gathered(self._write_referee(path, content), head)
        self._refuse(await judgment(), head, StoredTextRefusedError)

    async def upload_template(self, path: str, content: str) -> None:
        """Store ``content`` at ``path`` and evict its compiled entry.

        Every write of a stored object goes through here or :meth:`upload_bytes`, save media
        ingest's, which stores each ingested object at a fresh random id no stored object can
        name yet. Content a holder of ``path`` refuses raises :class:`StoredTextRefusedError` naming those holders
        and writes nothing; a holder record that cannot be read raises :class:`HolderUnreadableError`.

        The compiled-template cache keys entries by ``path`` and holds them until
        the cache TTL, so the single key is evicted after a successful upload to
        keep renders consistent with storage — the next render recompiles the new
        content.
        """
        await self._refuse_write(path, content)
        await self._storage().upload(path, content)
        self._evict_id(path)

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Store raw ``data`` at ``path`` with ``content_type`` and evict its compiled entry.

        The bytes twin of :meth:`upload_template`, refused the same way. A text-only provider
        refuses bytes that are not UTF-8 with ``UnicodeDecodeError``, which propagates.
        """
        await self._refuse_write(path, data)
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

    async def refuse_held_objects(self, paths: list[str]) -> None:
        """Raise what :meth:`delete_object` raises for the first held path of ``paths``; delete nothing.

        The holder check a delete of the set runs, for a caller that must know every delete of a set
        may proceed before it writes any of the set. What holds the set is read once and every path
        is judged on that one read. A holder record that cannot be read raises
        :class:`HolderUnreadableError` naming the first path; a process no start armed to read the
        holders raises :class:`~tai42_skeleton.template.errors.StoredFileHoldUnreadableError`.
        """
        if not paths:
            return
        holds = await self._holds(frozenset(paths), _file_delete_head(paths[0]), frozenset(paths[:1]))
        for path in paths:
            self._refuse(holds.of(frozenset({path})), _file_delete_head(path), StoredObjectHeldError)

    async def delete_object(self, path: str, *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored object at ``path`` unless a holder names it, directly or through a held text.

        A held object raises :class:`StoredObjectHeldError` naming its holders and deletes
        nothing; a holder record that cannot be read raises :class:`HolderUnreadableError`; a process
        no start armed to read the holders raises
        :class:`~tai42_skeleton.template.errors.StoredFileHoldUnreadableError`; a missing object
        raises ``FileNotFoundError``. ``standing`` is entered first: the held check and the
        provider's delete run inside it, so the holders are read while the stored files' records
        are locked and a configuration's write naming the object has committed or waits.
        """
        async with standing:
            await self._refuse_held(frozenset({path}), _file_delete_head(path))
            await self._storage().delete(path)

    async def delete_objects(self, paths: list[str], *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored objects at ``paths`` unless a stored object still names one of them.

        ``standing`` is entered first and :meth:`refuse_held_objects` runs inside it before anything
        is deleted, a refusal deleting and evicting nothing. The set
        is deleted in one provider call (``Storage.delete_objects``), an object already absent
        being deleted already; each path's compiled entry is evicted on every exit of that call,
        before ``standing`` exits. Every path is evicted though an eviction raises; the evictions'
        failures are raised together as one :class:`ExceptionGroup`.
        """
        async with standing:
            await self.refuse_held_objects(paths)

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
            await self._refuse_held(frozenset({path}), _file_delete_head(path))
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
        any of ``ids``, directly or through a held text that reaches one. ``standing`` is entered
        first and the held check runs inside it, as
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
