"""The stored file as an owned kind: its ownership record, the store that keeps it, and its registration.

A stored file is an object a principal added through the storage or the template door, named by
its key (its ``resource_id``), with one ownership record, kept in the one store the process chose
as it started: the skeleton database where it is configured, otherwise the storage provider
itself where one process alone writes the records. An object of the content store with no record
is no stored file to either door: neither lists nor reaches it, and a create refuses its key.

A configuration's write may hold records across the process's own reload (a settings-profile
apply's epoch build), so a hold or a claim waiting for the records lock is recorded on its
generation and parks its fork-gate job span while it waits, whichever store stands.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import ClassVar, Final, LiteralString, Protocol

from psycopg import AsyncCursor
from psycopg.rows import TupleRow
from tai42_contract.ownership import (
    EVERYONE,
    KindNoun,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipAct,
    OwnershipLevel,
    RecordOutOfReachError,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient, read_connection
from tai42_kit.db import component_store_configured, component_store_settings
from tai42_kit.ownership import whole_store_registration

from tai42_skeleton.app.reload_gate import hold_recorded
from tai42_skeleton.db import SKELETON_COMPONENT, not_configured_message
from tai42_skeleton.db.dedicated_pools import dedicated_pool
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.storage_provider import require_storage_provider, storage_provider
from tai42_skeleton.ownership import check_act, check_principal_acts

logger = logging.getLogger(__name__)

#: The stored file kind, a team thing named by its ``resource_id``.
FILE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM, key="files", feature="storage", noun=KindNoun(one="file", many="files")
)


#: The role of the skeleton database's dedicated pool the held and claimed records run on.
RECORDS_ROLE: Final = "stored-file-records"


class StoredFileOwnership(OwnedRecord):
    """A stored file's ownership fields; a stored file never fires by itself."""

    ownership_kind: ClassVar[OwnedKind] = FILE_KIND

    @property
    def shared_with_everyone(self) -> bool:
        """Whether the file is shared with ``*``: the one state a deployment-wide configuration may name it in."""
        return self.shared_with == EVERYONE


class HeldStoredFileRecords(Protocol):
    """The records a ``held`` or ``claim_or_hold`` block locked, as they stood when locked; its writes."""

    records: Mapping[str, StoredFileOwnership]

    async def remove(self, resource_ids: Collection[str]) -> None:
        """Remove the records of ``resource_ids``, landed at the block's exit."""
        ...

    async def put(self, resource_id: str, ownership: StoredFileOwnership) -> None:
        """Replace the held record of ``resource_id`` with ``ownership``, landed at the block's exit."""
        ...


class StoredFileRecordHomeRefusalError(RuntimeError):
    """The records' home refuses to hold a record at a key; the store wrote nothing there."""


class StoredFileOwnershipStore(Protocol):
    """The ownership records of the stored files, keyed by ``resource_id``."""

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        """The record of ``resource_id``, or ``None`` when it is no stored file."""
        ...

    async def get_many(self, resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        """The records of those of ``resource_ids`` that are stored files, by ``resource_id``, in one read."""
        ...

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        """Every stored file's ``resource_id`` and record, in ``resource_id`` order."""
        ...

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        """Every stored file whose key starts with ``prefix``: its ``resource_id`` and record, in ``resource_id`` order.

        ``prefix`` is ``""`` or :func:`tai42_contract.storage.directory_prefix` of a directory of
        store keys. A record under another key is never read.
        """
        ...

    async def ids_starting_with(self, prefixes: Collection[str]) -> list[str]:
        """The ``resource_id`` of every stored file whose key starts with one of ``prefixes``, in order, in one read.

        ``prefixes`` holds at least one text, each any text.
        """
        ...

    def held(self, resource_ids: Collection[str]) -> AbstractAsyncContextManager[HeldStoredFileRecords]:
        """Lock the records of ``resource_ids`` as they stand, in key order, through the block; land its writes at exit.

        An id with no record is absent from ``records``; a block that raises lands nothing. A
        landing the home refuses raises :class:`StoredFileRecordHomeRefusalError` and lands nothing
        of that record.
        """
        ...

    def claim_or_hold(
        self, resource_id: str, ownership: StoredFileOwnership
    ) -> AbstractAsyncContextManager[HeldStoredFileRecords]:
        """Claim ``resource_id`` with ``ownership``, or lock its record where it has one; held through the block.

        ``records`` holds the record that stood there, locked — none where the key was claimed. A
        second claim of the key, and a hold of a key whose record the block locked, wait for the
        block to land or roll back; a hold of a key the block claimed sees no record and does not
        wait. A block that raises lands nothing. A landing the home refuses raises
        :class:`StoredFileRecordHomeRefusalError` and lands nothing of that record.
        """
        ...

    async def prove_home(self) -> None:
        """Prove the records' home holds a record at its root; :class:`StoredFileRecordHomeRefusalError` where not.

        A directory beneath the root the home refuses is met at the act that writes there.
        """
        ...


class _PostgresHeldRecords:
    """The rows a :meth:`PostgresStoredFileOwnership.held` or ``claim_or_hold`` block locked, written on its cursor."""

    def __init__(self, cur: AsyncCursor[TupleRow], records: dict[str, StoredFileOwnership]) -> None:
        self._cur = cur
        self.records: Mapping[str, StoredFileOwnership] = records

    async def remove(self, resource_ids: Collection[str]) -> None:
        """Remove the records of ``resource_ids``, landed at the block's exit."""
        await self._cur.execute("DELETE FROM stored_file_ownership WHERE resource_id = ANY(%s)", (list(resource_ids),))

    async def put(self, resource_id: str, ownership: StoredFileOwnership) -> None:
        """Replace the held record of ``resource_id`` with ``ownership``; an id the block holds no record of raises."""
        if resource_id not in self.records:
            raise KeyError(f"stored file record {resource_id!r} is not held")
        await self._cur.execute(
            "UPDATE stored_file_ownership SET ownership = %s WHERE resource_id = %s",
            (Json(ownership.model_dump(mode="json")), resource_id),
        )


def _like_prefix(prefix: str) -> str:
    r"""The ``LIKE`` pattern matching every text that starts with ``prefix``, under the escape ``\``."""
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


class PostgresStoredFileOwnership:
    """The stored files' ownership records as rows of ``stored_file_ownership``.

    The reads run on the skeleton pool; a held or claimed record runs on the stored-file records'
    own pool (:data:`RECORDS_ROLE`), as its block holds the connection through an object's write
    or delete.
    """

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        """The record of ``resource_id``, or ``None`` when it is no stored file."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT ownership FROM stored_file_ownership WHERE resource_id = %s", (resource_id,))
            row = await cur.fetchone()
        return None if row is None else StoredFileOwnership.model_validate(row[0])

    async def get_many(self, resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        """The records of those of ``resource_ids`` that are stored files, by ``resource_id``, in one query."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT resource_id, ownership FROM stored_file_ownership WHERE resource_id = ANY(%s)",
                (list(resource_ids),),
            )
            rows = await cur.fetchall()
        return {resource_id: StoredFileOwnership.model_validate(raw) for resource_id, raw in rows}

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        """Every stored file's ``resource_id`` and record, in ``resource_id`` order."""
        return await self._listed("SELECT resource_id, ownership FROM stored_file_ownership ORDER BY resource_id")

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        """Every stored file whose key starts with ``prefix``: its ``resource_id`` and record, in ``resource_id`` order.

        The key's ``C`` collation makes the primary key's index serve the prefix read; ``LIKE``
        matches characters.
        """
        return await self._listed(
            "SELECT resource_id, ownership FROM stored_file_ownership "
            "WHERE resource_id LIKE %s ESCAPE '\\' ORDER BY resource_id",
            (_like_prefix(prefix),),
        )

    async def ids_starting_with(self, prefixes: Collection[str]) -> list[str]:
        """The ``resource_id`` of every stored file whose key starts with one of ``prefixes``, in order, in one query.

        One ``LIKE`` per prefix, so the primary key's index serves each as it serves :meth:`read_under`.
        """
        starts_with: LiteralString = "resource_id LIKE %s ESCAPE '\\'"
        starts_with_one: LiteralString = " OR ".join(starts_with for _ in prefixes)
        rows = await self._rows(
            f"SELECT resource_id FROM stored_file_ownership WHERE {starts_with_one} "  # noqa: S608 -- constant fragment
            "ORDER BY resource_id",
            tuple(_like_prefix(prefix) for prefix in prefixes),
        )
        return [resource_id for (resource_id,) in rows]

    async def _listed(
        self, query: LiteralString, params: tuple[str, ...] = ()
    ) -> list[tuple[str, StoredFileOwnership]]:
        rows = await self._rows(query, params)
        return [(resource_id, StoredFileOwnership.model_validate(raw)) for resource_id, raw in rows]

    async def _rows(self, query: LiteralString, params: tuple[str, ...]) -> list[TupleRow]:
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(query, params)
            return await cur.fetchall()

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldStoredFileRecords]:
        """Lock the records of ``resource_ids`` as they stand, in key order, through the block; land its writes at exit.

        The key order keeps two blocks over overlapping ids from deadlocking. One transaction holds
        one records-pool connection through the block; the connection's exit commits the block's
        writes, a block that raises rolls them back.
        """
        pool = await dedicated_pool(RECORDS_ROLE)
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT resource_id, ownership FROM stored_file_ownership "
                "WHERE resource_id = ANY(%s) ORDER BY resource_id FOR UPDATE",
                (list(resource_ids),),
            )
            rows = await cur.fetchall()
            yield _PostgresHeldRecords(
                cur, {resource_id: StoredFileOwnership.model_validate(raw) for resource_id, raw in rows}
            )

    @asynccontextmanager
    async def claim_or_hold(
        self, resource_id: str, ownership: StoredFileOwnership
    ) -> AsyncIterator[HeldStoredFileRecords]:
        """Claim ``resource_id`` with ``ownership``, or lock its record where it has one; held through the block.

        The primary key is the one arbiter: a conflict locks the standing row as ``DO UPDATE`` does,
        before its ``WHERE``, and ``WHERE false`` writes nothing, so the row is held unchanged; a
        conflicting row deleted under the statement makes Postgres retry the insert, which then
        claims the key. A second claim waits for this one to land or roll back. The connection's
        exit commits the block, a block that raises rolls it back.
        """
        pool = await dedicated_pool(RECORDS_ROLE)
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO stored_file_ownership (resource_id, ownership) VALUES (%s, %s) "
                "ON CONFLICT (resource_id) DO UPDATE SET ownership = EXCLUDED.ownership WHERE false "
                "RETURNING resource_id",
                (resource_id, Json(ownership.model_dump(mode="json"))),
            )
            if await cur.fetchone() is not None:
                yield _PostgresHeldRecords(cur, {})
                return
            await cur.execute("SELECT ownership FROM stored_file_ownership WHERE resource_id = %s", (resource_id,))
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError(f"stored file record {resource_id!r} neither claimed nor held")
            yield _PostgresHeldRecords(cur, {resource_id: StoredFileOwnership.model_validate(row[0])})

    async def prove_home(self) -> None:
        """Nothing to prove: the home is the skeleton database, whose readiness its own boot check holds."""


class _RecordedLockWaits:
    """``store`` whose ``held`` and ``claim_or_hold`` wait for the records lock as a recorded wait."""

    def __init__(self, store: StoredFileOwnershipStore) -> None:
        self._store = store

    async def get(self, resource_id: str) -> StoredFileOwnership | None:
        return await self._store.get(resource_id)

    async def get_many(self, resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        return await self._store.get_many(resource_ids)

    async def read_all(self) -> list[tuple[str, StoredFileOwnership]]:
        return await self._store.read_all()

    async def read_under(self, prefix: str) -> list[tuple[str, StoredFileOwnership]]:
        return await self._store.read_under(prefix)

    async def ids_starting_with(self, prefixes: Collection[str]) -> list[str]:
        return await self._store.ids_starting_with(prefixes)

    @asynccontextmanager
    async def held(self, resource_ids: Collection[str]) -> AsyncIterator[HeldStoredFileRecords]:
        async with hold_recorded(self._store.held(resource_ids)) as (_party, held):
            yield held

    @asynccontextmanager
    async def claim_or_hold(
        self, resource_id: str, ownership: StoredFileOwnership
    ) -> AsyncIterator[HeldStoredFileRecords]:
        async with hold_recorded(self._store.claim_or_hold(resource_id, ownership)) as (_party, held):
            yield held

    async def prove_home(self) -> None:
        await self._store.prove_home()


@dataclass(frozen=True)
class _Choice:
    """The store the process chose for the stored files' records; ``None`` where it chose none."""

    store: StoredFileOwnershipStore | None


_STORE: Final = PostgresStoredFileOwnership()

_NOT_CONFIGURED_NOUN = "stored file store"

_choice: _Choice | None = None


def choose_stored_file_store(*, workers: int, execution_backend: bool) -> None:
    """Choose, once for the process, where it keeps the stored files' records.

    ``workers`` is the deployment's count of ``tai serve`` workers and ``execution_backend``
    whether it registers an execution backend, whose worker runs the storage acts too. The
    skeleton database where it is configured; otherwise the storage provider where one process
    writes the records — one worker and no execution backend; otherwise none. A process that
    chose keeps its choice.
    """
    global _choice
    if _choice is not None:
        return
    if component_store_configured(SKELETON_COMPONENT):
        _choice = _Choice(_STORE)
    elif workers == 1 and not execution_backend:
        # The provider store's module reads this module's record types.
        from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX, ProviderStoredFileOwnership

        _choice = _Choice(ProviderStoredFileOwnership())
        logger.info(
            "stored files: their records are kept in the storage provider under %r, as no skeleton database is "
            "configured",
            STORED_FILE_RECORDS_PREFIX,
        )
    else:
        _choice = _Choice(None)


def _chosen() -> _Choice:
    if _choice is None:
        raise RuntimeError(
            "the stored files' records store is chosen as the process starts; this process has not chosen yet"
        )
    return _choice


def stored_file_ownership() -> StoredFileOwnershipStore:
    """The stored files' ownership store the process chose, the one seam every read of a stored file's record passes.

    A stored file needs the storage provider: with none registered this is the provider's ``501``,
    whichever store the process chose. With one, no store chosen (no database, more than one
    writer) is the store's ``501``.
    """
    choice = _chosen()
    require_storage_provider()
    store = choice.store
    if store is None:
        raise NotSupportedError(not_configured_message(_NOT_CONFIGURED_NOUN))
    return _RecordedLockWaits(store)


async def stored_ids_starting_with(prefixes: Collection[str]) -> list[str]:
    """The ``resource_id`` of every stored file whose key starts with one of ``prefixes``, at least one, in order.

    None where the process chose no store: it holds no stored file.
    """
    if _chosen().store is None:
        return []
    return await stored_file_ownership().ids_starting_with(prefixes)


async def prove_stored_file_records_home() -> None:
    """Prove, as the process starts, that the chosen store's home holds a record at its root; raise where not.

    A directory beneath the root the home refuses is refused at the act that writes there, nothing
    stored.

    Nothing to prove where the process chose no store, or where no storage provider is registered
    (every stored-file door is a ``501`` then).
    """
    store = _chosen().store
    if store is None:
        return
    if storage_provider() is None:
        return
    await store.prove_home()


async def reached_file(resource_id: str, act: OwnershipAct) -> StoredFileOwnership:
    """``resource_id``'s record once the one check lets the acting principal do ``act`` on it.

    A ``resource_id`` that is no stored file is out of reach.
    """
    return await file_in_reach(resource_id, await stored_file_ownership().get(resource_id), act)


async def reached_files_of(principal: str, resource_ids: Sequence[str], act: OwnershipAct) -> None:
    """Assert the one check lets ``principal`` do ``act`` on each of ``resource_ids``, read in one store read.

    An id that is no stored file is out of reach; an empty ``resource_ids`` reads no record.
    """
    if not resource_ids:
        return
    records = await stored_file_ownership().get_many(resource_ids)
    keyed = [(resource_id, _recorded(resource_id, records.get(resource_id))) for resource_id in resource_ids]
    await check_principal_acts(principal, keyed, act)


async def file_in_reach(
    resource_id: str, ownership: StoredFileOwnership | None, act: OwnershipAct
) -> StoredFileOwnership:
    """``ownership``, ``resource_id``'s record as read, once the one check lets the acting principal do ``act`` on it.

    A ``resource_id`` read with no record (``None``) is no stored file: out of reach.
    """
    recorded = _recorded(resource_id, ownership)
    await check_act(recorded, act, name=resource_id)
    return recorded


def _recorded(resource_id: str, ownership: StoredFileOwnership | None) -> StoredFileOwnership:
    if ownership is None:
        raise RecordOutOfReachError(FILE_KIND, resource_id)
    return ownership


async def _rewrite(resource_id: str, as_read: StoredFileOwnership, ownership: StoredFileOwnership) -> None:
    # The app that module reads imports this module.
    from tai42_skeleton.storage.file_renders import write_file_readers

    async def write() -> None:
        async with stored_file_ownership().held([resource_id]) as held:
            if held.records.get(resource_id) != as_read:
                raise RecordOutOfReachError(FILE_KIND, resource_id)
            await held.put(resource_id, ownership)

    await write_file_readers(resource_id, write)


async def _read_all() -> list[tuple[str, StoredFileOwnership]]:
    if storage_provider() is None:
        return []
    return await stored_file_ownership().read_all()


async def _remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
    if storage_provider() is None:
        return list(names)
    # The door's module reads this module's record types.
    from tai42_skeleton.operations.storage import remove_files_with_owner

    return await remove_files_with_owner(owner, names)


def stored_file_registration() -> OwnedKindRegistration:
    """The stored file kind's ownership registration, over the ownership store.

    With no storage provider registered the kind holds no stored file: it lists none, and an act
    naming one finds it out of reach.
    """
    return whole_store_registration(
        FILE_KIND,
        read_all=_read_all,
        rewrite=_rewrite,
        remove_with_owner=_remove_with_owner,
        share_route="/api/storage/resources/{resource_id:path}/share",
    )


__all__ = [
    "FILE_KIND",
    "RECORDS_ROLE",
    "HeldStoredFileRecords",
    "PostgresStoredFileOwnership",
    "StoredFileOwnership",
    "StoredFileOwnershipStore",
    "StoredFileRecordHomeRefusalError",
    "choose_stored_file_store",
    "file_in_reach",
    "prove_stored_file_records_home",
    "reached_file",
    "reached_files_of",
    "stored_file_ownership",
    "stored_file_registration",
    "stored_ids_starting_with",
]
