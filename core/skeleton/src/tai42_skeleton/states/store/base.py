"""The internal cross-mixin seam of the composed store.

The methods each concern mixin reaches through the assembled :class:`PostgresStatesStore`'s MRO, declared
once so every mixin type-checks its sibling calls. The concrete implementations live on the connection,
record-read, record-write and migration mixins.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, Literal, Protocol

from jsonschema import Draft202012Validator
from psycopg import AsyncConnection
from tai42_contract.states.models import CompletedOrigin, StateSubject

if TYPE_CHECKING:
    from .migrations import RecordMigration


class ApplyEntry(Protocol):
    """What a write path applies a declaration version with: the document validator and the composed paths."""

    @property
    def validator(self) -> Draft202012Validator:
        """Validates a whole record document against the effective schema."""
        ...

    @property
    def regime_paths(self) -> list[tuple[list[Any], str, str]]:
        """The absolute regime rules ``(path, regime, template)`` over every attachment."""
        ...

    @property
    def traced_paths(self) -> tuple[tuple[str | int, ...], ...]:
        """The attach paths under which a write stamps ``_trace``."""
        ...


class ApplyEntrySource(Protocol):
    """Serves the :class:`ApplyEntry` for a declaration ``version`` read under the write's lock, on its cursor."""

    async def write_entry(self, cur: Any, state: str, version: int) -> ApplyEntry:
        """The entry built at ``version``; a miss loads it on ``cur`` (the write's transaction)."""
        ...


class _StoreBase(ABC):
    """The cross-mixin method contract every concern mixin builds on."""

    @abstractmethod
    async def lock_declarations(self, names: list[str], *, conn: AsyncConnection[Any]) -> None:
        """Lock the named declaration rows for update."""

    @staticmethod
    @abstractmethod
    async def _share_declarations(cur: Any, names: Iterable[str]) -> set[str]:
        """Lock the named declaration rows ``FOR SHARE`` on the cursor's transaction; the names that stand."""

    @abstractmethod
    async def _outbox_take_state(self, cur: Any, state: str) -> None:
        """Take the part of ``state``, whose declaration the caller deletes, off every pending save."""

    @abstractmethod
    async def restamp_attached(self, templates: Sequence[str], *, conn: AsyncConnection[Any]) -> None:
        """Stamp a new version on every declaration one of ``templates`` is attached on."""

    @abstractmethod
    def _write_cursor(self, conn: AsyncConnection[Any] | None) -> AbstractAsyncContextManager[Any]:
        """The cursor a write runs on — a new pooled transaction, or the caller's when ``conn`` is threaded in."""

    @abstractmethod
    def _read_cursor(self, conn: AsyncConnection[Any] | None) -> AbstractAsyncContextManager[Any]:
        """The cursor a read runs on — a plain pooled connection, or the caller's transaction when threaded in."""

    @abstractmethod
    def begin(self) -> AbstractAsyncContextManager[AsyncConnection[Any]]:
        """A pooled connection with an open transaction — the atomic boundary for multi-statement callers."""

    @staticmethod
    @abstractmethod
    def stream_state_records(conn: AsyncConnection[Any], state: str) -> AsyncGenerator[dict[str, Any]]:
        """Every record of ``state`` in subject order, streamed on ``conn``'s transaction."""

    @abstractmethod
    async def _resolve_subject(
        self, cur: Any, state: str, subject: StateSubject, *, check_outbox: bool
    ) -> tuple[str, str]:
        """The canonical ``(kind, key)`` for ``subject``, resolved through the alias table on the cursor.

        ``check_outbox`` raises when the subject's record has an unapplied pending save.
        """

    @staticmethod
    @abstractmethod
    async def _survivors_of(
        cur: Any, names: Sequence[tuple[str, StateSubject]]
    ) -> dict[tuple[str, StateSubject], StateSubject]:
        """The surviving subject of each ``(state, subject)`` in ``names`` that is merged into another."""

    @staticmethod
    @abstractmethod
    async def _lock_declaration(cur: Any, state: str, mode: Literal["SHARE", "UPDATE"]) -> tuple[int, list[str]]:
        """Lock the declaration row and read ``(version, subject_kinds)``; an undeclared state raises."""

    @staticmethod
    @abstractmethod
    async def _insert_write(
        cur: Any,
        state: str,
        tk: str,
        tn: str,
        kind: str,
        key: str,
        seq: float | None,
        origin: CompletedOrigin,
        paths: list[list[Any]],
        op_id: str | None,
    ) -> None:
        """Record one ``state_writes`` provenance row in the caller's transaction."""

    @abstractmethod
    async def _migrate_records(
        self,
        cur: Any,
        state: str,
        records: AsyncIterator[dict[str, Any]],
        migration: RecordMigration,
        *,
        from_version: int,
        to_version: int,
    ) -> int:
        """Replace every streamed record with its migrated document, record the migration; count the rewritten."""
