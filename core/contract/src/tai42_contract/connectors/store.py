"""Abstract base class for the persistence of connections: each one's facts and its sealed secrets.

The store keeps a connection's facts readable and treats the blob sealing its secrets as opaque
bytes; the AES-GCM boundary lives in the implementation's crypto layer.

Writes are serialized by a per-connection lock held by the caller
(lock-on-write). A slow write-back (e.g. a refresh that retries past the lock's
TTL) can still race a peer on another replica, so ``put`` additionally offers an
atomic compare-and-set (``expected_blob``) the caller uses to commit only when no
peer has rotated the stored blob meanwhile. No write changes a fact and leaves a held secret's
blob as it was, so that blob stands for the version of the whole connection, its facts among it;
the session's end alone moves without it.

Every method is ``async``; implementations off-load any blocking I/O inside the
method so callers ``await`` directly.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from tai42_contract.connectors.errors import ConnectorError
from tai42_contract.connectors.models import ConnectionFacts
from tai42_contract.errors import ErrorKind


@dataclass(frozen=True)
class ConnectionSlot:
    """One of the slots of a ``one`` connector: a principal's ``private`` one, or the connector's ``shared`` one.

    A slot is held by one connection at most, the one whose facts say ``single``.
    """

    connector_id: str
    owner: str
    visibility: Literal["private", "shared"]


@dataclass(frozen=True)
class StoredConnection:
    """A connection as the store holds it: its facts, the blob sealing its secrets, and when its session lapses.

    ``blob`` is empty where the connection was ended with its secrets dropped unread. A session
    with no ``session_expires_at`` never lapses.
    """

    facts: ConnectionFacts
    blob: bytes
    session_expires_at: datetime | None


@dataclass(frozen=True)
class SlotHolder:
    """The connection holding a slot, and whether its session has lapsed."""

    connection_id: str
    lapsed: bool


def slot_of(facts: ConnectionFacts) -> ConnectionSlot:
    """The slot ``facts``' connector, a ``one`` connector, gives a connection of that owner and visibility."""
    return ConnectionSlot(connector_id=facts.connector_id, owner=facts.owner, visibility=facts.visibility)


class ConnectionSlotTakenError(ConnectorError):
    """A write the store refused because the slot it claims is held."""

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, slot: ConnectionSlot):
        """Build the error naming the ``slot`` that is held, and its owner where it is a private one."""
        held = f"connector {slot.connector_id!r} already holds a {slot.visibility} connection"
        super().__init__(held if slot.visibility == "shared" else f"{held} of {slot.owner!r}")
        self.slot = slot


class ConnectionAccountTakenError(ConnectorError):
    """A write the store refused because another connection of the ``many`` connector holds its account."""

    __tai_error_kind__ = ErrorKind.CONFLICT

    def __init__(self, account_identity: str):
        """Build the error naming the ``account_identity`` that is connected."""
        super().__init__(f"{account_identity} is already connected")
        self.account_identity = account_identity


class ConnectorTokenStore(ABC):
    """Per-connection persistence of the facts and the sealed secrets.

    Single-namespace: each deployment owns its store, so ``connection_id``
    (a uuid4) is unique on its own and keys every record. A session that has lapsed
    is missing to every read but those that say otherwise.
    """

    @abstractmethod
    async def get(
        self, connection_id: str, *, include_expired: bool = False, durable: bool = False
    ) -> StoredConnection | None:
        """Return the connection, or ``None`` if it is missing.

        By default a connection whose ``session_expires_at`` has passed is treated as
        missing (returns ``None``): token-serving reads and list projections must
        never surface an expired session. ``include_expired=True`` lifts that
        filter, so an expired connection remains removable (revoke upstream + delete)
        instead of stranding its ciphertext forever.

        ``durable=True`` reads the durable store and never a cache in front of it: the
        read of an act that decides on the connection under its record's lock.

        Implementations MUST raise on every failure that is NOT a clean
        "the record does not exist" — never return ``None`` to mask a
        transient backend error. A malformed ``connection_id`` raises
        :class:`~tai42_contract.connectors.errors.MalformedConnectionIdError`.
        """

    @abstractmethod
    async def put(
        self, connection: StoredConnection, *, create_only: bool = False, expected_blob: bytes | None = None
    ) -> bool:
        """Write the connection whole: its facts, its blob and its session's end.

        Returns ``True`` when the write committed, ``False`` when an ``expected_blob`` compare-and-set
        lost (see below).

        ``create_only=True`` requires the connection to be new — an existing one
        at this id raises :class:`ConnectorError` (dup-connection guard).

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

        A connection whose facts say ``single`` claims its slot (:func:`slot_of`): held by another
        connection, lapsed or live, the write raises :class:`ConnectionSlotTakenError`. A ``many``
        connector's connection not ``revoked`` that has an ``account_identity`` claims the account: the
        same write deletes a lapsed connection holding it, and held by a live one it raises
        :class:`ConnectionAccountTakenError`.
        """

    @abstractmethod
    async def delete(self, connection_id: str) -> None:
        """Hard-delete the stored connection. Idempotent."""

    @abstractmethod
    async def delete_lapsed_slot_holder(self, slot: ConnectionSlot, *, claimant: str) -> StoredConnection | None:
        """Delete the lapsed connection holding ``slot``, in one statement, and return it as it stood.

        ``None``, nothing deleted, where the slot is free, or held by a live connection or by
        ``claimant``, the connection whose write claims the slot.
        """

    @abstractmethod
    async def live_connections(self, connector_id: str | None = None) -> list[StoredConnection]:
        """Every connection whose session has not lapsed, of ``connector_id`` alone where given.

        One durable read, in ``connection_id`` order.
        """

    @abstractmethod
    async def usable_connections(self, connector_id: str, principal: str) -> list[StoredConnection]:
        """The live connections of ``connector_id`` that ``principal`` may use, in ``connection_id`` order.

        The principal's own ``private`` connections and every ``shared`` one, in one durable read;
        no other principal's private connection is returned.
        """

    @abstractmethod
    async def account_connection(self, connector_id: str, account_identity: str) -> StoredConnection | None:
        """The live connection of the ``many`` connector ``connector_id`` holding ``account_identity``.

        One durable read; a ``revoked`` connection holds no account.
        """

    @abstractmethod
    async def slot_holder(self, slot: ConnectionSlot) -> SlotHolder | None:
        """The connection holding ``slot``, whatever its session, or ``None`` while it is free.

        A lapsed holder is served by no read: a private slot's is deleted by the write of another
        connection of its owner's that claims the slot, and the shared slot's is replaced by a share.
        """
