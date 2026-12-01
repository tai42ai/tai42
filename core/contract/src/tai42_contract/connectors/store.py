"""Abstract base class for per-connection encrypted-blob persistence.

The store treats the blob as opaque bytes; the AES-GCM boundary lives in the
implementation's crypto layer.

Writes are serialized by a per-connection lock held by the caller
(lock-on-write). A slow write-back (e.g. a refresh that retries past the lock's
TTL) can still race a peer on another replica, so ``put`` additionally offers an
atomic compare-and-set (``expected_blob``) the caller uses to commit only when no
peer has rotated the stored blob meanwhile.

Every method is ``async``; implementations off-load any blocking I/O inside the
method so callers ``await`` directly.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from tai42_contract.connectors.errors import ConnectorError
from tai42_contract.errors import ErrorKind


@dataclass(frozen=True)
class ConnectionSlot:
    """The plaintext identity a store keeps beside the ciphertext, to arbitrate a connector's cardinality.

    ``single`` marks a record its connector's slot arbitrates: the store holds at most one such
    ``private`` connection per ``(connector_id, owner)`` and at most one such ``shared`` one per
    ``connector_id``. Every connection of a ``one`` connector is ``single`` but a replaced record
    written beside its owner's private one, which holds no slot until a write of it claims the slot;
    a ``many`` connector's connections are never arbitrated.
    """

    connector_id: str
    owner: str
    visibility: Literal["private", "shared"]
    single: bool


@dataclass(frozen=True)
class LiveConnection:
    """A connection whose session has not lapsed, with its plaintext slot and its ciphertext as stored.

    ``single`` is the slot's arbitrated flag as the row holds it: whether the record holds the slot
    its ``visibility`` names.
    """

    connection_id: str
    owner: str
    visibility: Literal["private", "shared"]
    single: bool
    blob: bytes


@dataclass(frozen=True)
class SlotHolder:
    """The record holding a ``single`` slot, and whether its session has lapsed."""

    connection_id: str
    lapsed: bool


class ConnectionSlotTakenError(ConnectorError):
    """A write the store refused because the connector's one slot of that visibility is held."""

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, slot: ConnectionSlot):
        """Build the error naming the ``slot`` that is held."""
        super().__init__(
            f"connector {slot.connector_id!r} already holds a {slot.visibility} connection of {slot.owner!r}"
        )
        self.slot = slot


class ConnectorTokenStore(ABC):
    """Per-connection encrypted-blob persistence.

    Single-namespace: each deployment owns its store, so ``connection_id``
    (a uuid4) is unique on its own and keys every record.
    """

    @abstractmethod
    async def get(self, connection_id: str, *, include_expired: bool = False) -> bytes | None:
        """Return the stored blob, or ``None`` if the record is missing.

        By default a record whose ``session_expires_at`` has passed is treated as
        missing (returns ``None``): token-serving reads and list projections must
        never surface an expired session. ``include_expired=True`` lifts that
        filter and returns the still-stored blob of an expired record — used ONLY
        by the doors that reach a lapsed record (the disconnect; a slot claim's purge
        of a lapsed holder; the share's replacement of the deployment's shared
        connection), so an expired connection remains removable (revoke upstream +
        delete blob) instead of stranding its ciphertext forever.

        Implementations MUST raise on every failure that is NOT a clean
        "the record does not exist" — never return ``None`` to mask a
        transient backend error.
        """

    @abstractmethod
    async def put(
        self,
        connection_id: str,
        blob: bytes,
        *,
        create_only: bool = False,
        expected_blob: bytes | None = None,
        session_expires_at: datetime | None = None,
        slot: ConnectionSlot | None = None,
    ) -> bool:
        """Write the blob.

        Returns ``True`` when the write committed, ``False`` when an ``expected_blob`` compare-and-set
        lost (see below).

        ``create_only=True`` requires the record to be new — an existing record
        at this key raises :class:`ConnectorError` (dup-connection guard).

        ``expected_blob`` is an atomic compare-and-set guard. When provided, the
        store commits ONLY if the currently-stored blob equals ``expected_blob``;
        the comparison and the write happen atomically inside the store (no
        re-read-then-write window), so two replicas racing the same record cannot
        both win. On a match the write commits and ``put`` returns ``True``; on a
        mismatch (a peer rotated the stored blob first, or the record is gone) the
        write does NOT happen and ``put`` returns ``False`` so the caller learns
        it lost and can re-read the peer's record instead of clobbering it.
        ``expected_blob`` and ``create_only`` are mutually exclusive — a
        create-or-nothing write and a replace-this-exact-blob write are different
        intents; passing both raises :class:`ValueError`. When ``expected_blob``
        is ``None`` this is a plain upsert that always commits (returns ``True``).

        ``session_expires_at`` is the effective session/refresh-token expiry the
        caller computed (provider expiry capped by ``CONNECTORS_MAX_SESSION_TTL``).
        The store holds opaque ciphertext and cannot read the per-record expiry,
        so the caller passes it in; the redis-pg store uses it as the Redis TTL
        and persists it as a column so a cache miss repopulates with the
        remaining lifetime. ``None`` means no caller-supplied expiry.

        ``slot`` is the connection's plaintext identity (:class:`ConnectionSlot`), persisted
        alongside the ciphertext so the store arbitrates a ``one`` connector's slots durably. It is
        required whenever ``expected_blob`` is ``None`` — a ``create_only`` insert or any plain
        upsert — and a write that would take a held slot raises :class:`ConnectionSlotTakenError`.
        A compare-and-set replace of an existing record writes the slot it is given and keeps the
        stored one for ``None``.
        """

    @abstractmethod
    async def delete(self, connection_id: str) -> None:
        """Hard-delete the stored blob. Idempotent."""

    @abstractmethod
    async def live_connections(self) -> list[LiveConnection]:
        """Every connection whose session has not lapsed, with its slot and ciphertext, in ``connection_id`` order.

        One durable read; a lapsed session is filtered out as ``get`` filters it.
        """

    @abstractmethod
    async def live_connection(self, connection_id: str) -> LiveConnection | None:
        """The connection ``connection_id`` with its slot and ciphertext, or ``None`` while it is missing or lapsed.

        One durable read; a malformed ``connection_id`` raises as ``get`` does.
        """

    @abstractmethod
    async def usable_connections(self, connector_id: str, principal: str) -> list[LiveConnection]:
        """The live connections of ``connector_id`` that ``principal`` may use, in ``connection_id`` order.

        The principal's own ``private`` connections and every ``shared`` one, each with its
        ciphertext, in one durable read (a lapsed session filtered out as ``get`` filters it); no
        other principal's private connection is returned.
        """

    @abstractmethod
    async def slot_holder(self, slot: ConnectionSlot) -> SlotHolder | None:
        """The record holding the ``single`` ``slot``, whatever its session, or ``None`` while it is free.

        The slot's holder is the record its index arbitrates — the owner's ``private`` one, or the
        deployment's ``shared`` one — lapsed or live. A lapsed record is served by no read: the
        private slot it holds is claimed by a write of another record of its owner's as their
        private one, which purges it, and the shared slot by a share, which replaces it.
        """
