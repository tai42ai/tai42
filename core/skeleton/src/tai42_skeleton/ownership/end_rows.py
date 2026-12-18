"""``principal_ends``: one row per ended principal that had something to work on, and the hold its worker keeps on it.

The row's ``works_on`` is what the act works on; ``expired``, ``revoked``, ``removed_with_account``,
``passed`` and ``needs_key`` are what each step did, each written by the step that did it in one
write fenced by the worker's hold, or by the close of an act not done. Every write is made on the
connection of the principal guard's transaction it runs under, exclusive or shared; the
completer's take opens its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal, cast

from tai42_contract.access_control.models import PrincipalKind
from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.ownership.holds import LAPSED, LEASE_AHEAD, lease_seconds

EndKind = Literal["disabled", "removed"]


@dataclass(frozen=True, slots=True)
class KindNames:
    """The names of one registered kind's records, with the kind's key and its many-form noun."""

    kind: str
    noun: str
    names: list[str]

    def as_json(self) -> dict[str, Any]:
        """The JSON form a row keeps."""
        return {"kind": self.kind, "noun": self.noun, "names": self.names}


@dataclass(frozen=True, slots=True)
class RevokedConnection:
    """A connection the act revoked, with the vendor's answer to the revocation of its grant."""

    name: str
    vendor_revocation: str | None


@dataclass(frozen=True, slots=True)
class WorksOn:
    """What one end works on: sessions to expire, connections to revoke, records to remove and to pass."""

    expire: list[str] = field(default_factory=list)
    revoke: list[str] = field(default_factory=list)
    remove: list[KindNames] = field(default_factory=list)
    passes: list[KindNames] = field(default_factory=list)

    def count(self) -> int:
        """How many things the end works on."""
        listed = sum(len(group.names) for group in (*self.remove, *self.passes))
        return len(self.expire) + len(self.revoke) + listed

    def as_json(self) -> dict[str, Any]:
        """The JSON form a row keeps."""
        return {
            "expire": self.expire,
            "revoke": self.revoke,
            "remove": [group.as_json() for group in self.remove],
            "pass": [group.as_json() for group in self.passes],
        }


def _kind_names(values: list[dict[str, Any]]) -> list[KindNames]:
    return [KindNames(kind=value["kind"], noun=value["noun"], names=list(value["names"])) for value in values]


def works_on_of(value: dict[str, Any]) -> WorksOn:
    """The :class:`WorksOn` a row's JSON holds."""
    return WorksOn(
        expire=list(value["expire"]),
        revoke=list(value["revoke"]),
        remove=_kind_names(value["remove"]),
        passes=_kind_names(value["pass"]),
    )


@dataclass(frozen=True, slots=True)
class EndRow:
    """One ended principal's record: who ended, who performed it, who receives, and what each step did."""

    id: str
    principal: str
    principal_name: str
    principal_kind: PrincipalKind
    performed_by: str
    performed_by_name: str
    administrator: str
    administrator_name: str
    administrator_kind: PrincipalKind
    kind: EndKind
    works_on: WorksOn
    expired: list[str]
    revoked: list[RevokedConnection]
    removed_with_account: list[KindNames]
    passed: list[KindNames]
    needs_key: list[str]
    written_at: datetime
    done_at: datetime | None
    administrator_told_at: datetime | None
    owner_told_at: datetime | None

    @property
    def self_ended(self) -> bool:
        """Whether the ended principal performed its own end: its readers are the remaining administrators."""
        return self.performed_by == self.principal


_COLUMNS: Final = (
    "id, principal, principal_name, principal_kind, performed_by, performed_by_name, administrator, "
    "administrator_name, administrator_kind, kind, works_on, expired, revoked, removed_with_account, passed, "
    "needs_key, written_at, done_at, administrator_told_at, owner_told_at"
)

_INSERT_SQL: Final = (
    "INSERT INTO principal_ends (id, principal, principal_name, principal_kind, performed_by, performed_by_name, "  # noqa: S608 -- constant fragments
    "administrator, administrator_name, administrator_kind, kind, works_on, holder, lease_until) "
    "VALUES (%(id)s, %(principal)s, %(principal_name)s, %(principal_kind)s, %(performed_by)s, %(performed_by_name)s, "
    "%(administrator)s, %(administrator_name)s, %(administrator_kind)s, %(kind)s, %(works_on)s, %(holder)s, "
    f"{LEASE_AHEAD}) RETURNING {_COLUMNS}"
)

_REPOINT_SQL: Final = (
    "UPDATE principal_ends SET administrator = %(to)s, administrator_name = %(name)s, administrator_kind = %(kind)s "
    "WHERE administrator = %(principal)s AND administrator_told_at IS NULL"
)

_RECEIPTS_SQL: Final = (
    "SELECT works_on FROM principal_ends WHERE administrator = %(principal)s AND administrator_told_at IS NULL"
)

_OPEN_SQL: Final = (
    f"SELECT {_COLUMNS} FROM principal_ends WHERE principal = %(principal)s AND done_at IS NULL "  # noqa: S608 -- constant fragment
    "ORDER BY written_at FOR UPDATE"
)

_TALLIES: Final = (
    "expired = %(expired)s, revoked = %(revoked)s, removed_with_account = %(removed_with_account)s, "
    "passed = %(passed)s, needs_key = %(needs_key)s"
)

# Unfenced: it runs under the guard's exclusive lock, where no step of any record is in flight.
_CLOSE_SQL: Final = f"UPDATE principal_ends SET {_TALLIES}, done_at = now(), holder = NULL WHERE id = %(id)s"  # noqa: S608 -- constant fragment

_WORKS_ON_SQL: Final = "UPDATE principal_ends SET works_on = %(works_on)s WHERE id = %(id)s"

_READ_SQL: Final = f"SELECT {_COLUMNS} FROM principal_ends WHERE id = %(id)s"  # noqa: S608 -- constant fragment

_ENDED_PARTY_SQL: Final = (
    "SELECT principal, principal_name, principal_kind FROM principal_ends WHERE principal = %(principal)s "
    "ORDER BY written_at DESC LIMIT 1"
)

_STEP_SQL: Final = (
    f"UPDATE principal_ends SET {_TALLIES}, "  # noqa: S608 -- constant fragments
    f"done_at = CASE WHEN %(done)s THEN now() ELSE NULL END, lease_until = {LEASE_AHEAD} "
    "WHERE id = %(id)s AND holder = %(holder)s AND done_at IS NULL"
)

# A told write releases the hold unless the record's other tell is still owed and written next by this worker;
# the administrator's lands only on the record still naming the administrator told.
_ADMINISTRATOR_TOLD_SQL: Final = (
    "UPDATE principal_ends SET administrator_told_at = now(), "
    "holder = CASE WHEN %(release)s THEN NULL ELSE holder END "
    "WHERE id = %(id)s AND holder = %(holder)s AND administrator = %(administrator)s"
)

_OWNER_TOLD_SQL: Final = (
    "UPDATE principal_ends SET owner_told_at = now(), holder = NULL WHERE id = %(id)s AND holder = %(holder)s"
)

_RELEASE_SQL: Final = "UPDATE principal_ends SET holder = NULL WHERE id = %(id)s AND holder = %(holder)s"

_RENEW_SQL: Final = f"UPDATE principal_ends SET lease_until = {LEASE_AHEAD} WHERE id = %(id)s AND holder = %(holder)s"  # noqa: S608 -- constant fragment

# A record owed: not done; done and its administrator's tell not written while its reader stands enabled
# (the remaining administrators, who stand, for a self-ended principal's); a ``disabled`` record done whose
# principal stands enabled again and is not yet told. The candidates are read off the three partial indexes
# into an array first, so the take never scans the records done and told. One record is taken, the oldest
# not in ``passed``, so a hold is taken only when its record is worked.
_TAKE_OWED_SQL: Final = (
    f"UPDATE principal_ends SET holder = %(holder)s, lease_until = {LEASE_AHEAD} "  # noqa: S608 -- constant fragment
    "WHERE id = (SELECT e.id FROM principal_ends e "
    "WHERE e.id = ANY(ARRAY(SELECT id FROM principal_ends WHERE done_at IS NULL "
    "UNION SELECT id FROM principal_ends WHERE administrator_told_at IS NULL "
    "UNION SELECT id FROM principal_ends WHERE kind = 'disabled' AND owner_told_at IS NULL)) "
    f"AND NOT (e.id = ANY(%(passed)s::uuid[])) AND {LAPSED} AND (e.done_at IS NULL "
    "OR (e.administrator_told_at IS NULL AND (e.performed_by = e.principal OR EXISTS "
    "(SELECT 1 FROM access_control_principals p WHERE p.user_id = e.administrator AND NOT p.disabled))) "
    "OR (e.kind = 'disabled' AND e.owner_told_at IS NULL AND EXISTS "
    "(SELECT 1 FROM access_control_principals p WHERE p.user_id = e.principal AND NOT p.disabled))) "
    f"ORDER BY e.written_at LIMIT 1 FOR UPDATE OF e SKIP LOCKED) RETURNING {_COLUMNS}"
)


def _row(values: tuple[Any, ...]) -> EndRow:
    named = dict(zip((column.strip() for column in _COLUMNS.split(",")), values, strict=True))
    return EndRow(
        id=str(named["id"]),
        principal=named["principal"],
        principal_name=named["principal_name"],
        principal_kind=cast("PrincipalKind", named["principal_kind"]),
        performed_by=named["performed_by"],
        performed_by_name=named["performed_by_name"],
        administrator=named["administrator"],
        administrator_name=named["administrator_name"],
        administrator_kind=cast("PrincipalKind", named["administrator_kind"]),
        kind=cast("EndKind", named["kind"]),
        works_on=works_on_of(named["works_on"]),
        expired=list(named["expired"]),
        revoked=[
            RevokedConnection(name=item["name"], vendor_revocation=item["vendor_revocation"])
            for item in named["revoked"]
        ],
        removed_with_account=_kind_names(named["removed_with_account"]),
        passed=_kind_names(named["passed"]),
        needs_key=list(named["needs_key"]),
        written_at=named["written_at"],
        done_at=named["done_at"],
        administrator_told_at=named["administrator_told_at"],
        owner_told_at=named["owner_told_at"],
    )


@dataclass(frozen=True, slots=True)
class EndParty:
    """A principal named on an end's record: its id, its display name and its kind, as its row stood."""

    principal: str
    name: str
    kind: PrincipalKind


async def insert_end_on(
    conn: Any,
    *,
    end_id: str,
    principal: EndParty,
    performer: EndParty,
    kind: EndKind,
    works_on: WorksOn,
    holder: str,
) -> EndRow:
    """Write the end's record on ``conn``'s transaction, its receiver the performer, held by ``holder``."""
    async with conn.cursor() as cursor:
        await cursor.execute(
            _INSERT_SQL,
            {
                "id": end_id,
                "principal": principal.principal,
                "principal_name": principal.name,
                "principal_kind": principal.kind,
                "performed_by": performer.principal,
                "performed_by_name": performer.name,
                "administrator": performer.principal,
                "administrator_name": performer.name,
                "administrator_kind": performer.kind,
                "kind": kind,
                "works_on": Json(works_on.as_json()),
                "holder": holder,
                "lease": lease_seconds(),
            },
        )
        return _row(await cursor.fetchone())


async def repoint_receipts_on(conn: Any, principal: str, to: EndParty) -> None:
    """Re-point every record ``principal`` receives and is not yet told of to ``to``, on ``conn``'s transaction."""
    async with conn.cursor() as cursor:
        await cursor.execute(
            _REPOINT_SQL, {"principal": principal, "to": to.principal, "name": to.name, "kind": to.kind}
        )


async def pending_receipts_on(conn: Any, principal: str) -> int:
    """How many things pass to ``principal``, or are owed to them to read, on records not yet told."""
    async with conn.cursor() as cursor:
        await cursor.execute(_RECEIPTS_SQL, {"principal": principal})
        return sum(works_on_of(values[0]).count() for values in await cursor.fetchall())


async def open_ends_on(conn: Any, principal: str) -> list[EndRow]:
    """Every record of ``principal`` not done, oldest first, locked on ``conn``'s transaction."""
    async with conn.cursor() as cursor:
        await cursor.execute(_OPEN_SQL, {"principal": principal})
        return [_row(values) for values in await cursor.fetchall()]


async def close_end_on(conn: Any, row: EndRow) -> None:
    """Write ``row``'s tallies on ``conn`` and end its act: ``done_at`` set, its hold released."""
    async with conn.cursor() as cursor:
        await cursor.execute(_CLOSE_SQL, _tallies(row))


async def release_pass_claim_on(conn: Any, principal: str, kind: str, name: str) -> None:
    """Take ``kind``'s record ``name`` out of what every record of ``principal`` not done passes, on ``conn``."""
    for row in await open_ends_on(conn, principal):
        passes = [
            KindNames(kind=group.kind, noun=group.noun, names=[other for other in group.names if other != name])
            if group.kind == kind
            else group
            for group in row.works_on.passes
        ]
        kept = [group for group in passes if group.names]
        if kept == row.works_on.passes:
            continue
        works_on = WorksOn(
            expire=row.works_on.expire, revoke=row.works_on.revoke, remove=row.works_on.remove, passes=kept
        )
        async with conn.cursor() as cursor:
            await cursor.execute(_WORKS_ON_SQL, {"id": row.id, "works_on": Json(works_on.as_json())})


async def read_end_on(conn: Any, end_id: str) -> EndRow:
    """The record ``end_id`` as it stands on ``conn``; one that is not there raises ``LookupError``."""
    async with conn.cursor() as cursor:
        await cursor.execute(_READ_SQL, {"id": end_id})
        values = await cursor.fetchone()
    if values is None:
        raise LookupError(f"principal end {end_id} is not on record")
    return _row(values)


async def ended_party_on(conn: Any, principal: str) -> EndParty | None:
    """``principal`` as its newest end's record names it, on ``conn``; ``None`` where no end of it is on record."""
    async with conn.cursor() as cursor:
        await cursor.execute(_ENDED_PARTY_SQL, {"principal": principal})
        values = await cursor.fetchone()
    if values is None:
        return None
    return EndParty(principal=values[0], name=values[1], kind=cast("PrincipalKind", values[2]))


def _tallies(row: EndRow) -> dict[str, Any]:
    """``row``'s id and what each step did, as the writes bind them."""
    return {
        "id": row.id,
        "expired": Json(row.expired),
        "revoked": Json([{"name": item.name, "vendor_revocation": item.vendor_revocation} for item in row.revoked]),
        "removed_with_account": Json([group.as_json() for group in row.removed_with_account]),
        "passed": Json([group.as_json() for group in row.passed]),
        "needs_key": Json(row.needs_key),
    }


async def write_step_on(conn: Any, row: EndRow, holder: str, *, done: bool) -> bool:
    """Write ``row``'s tallies on ``conn``, fenced by ``holder`` on a record not done; ``done`` sets ``done_at``.

    ``False`` where the hold is another's or the record is done: the step wrote nothing.
    """
    async with conn.cursor() as cursor:
        await cursor.execute(_STEP_SQL, {**_tallies(row), "holder": holder, "done": done, "lease": lease_seconds()})
        return bool(cursor.rowcount == 1)


async def _fenced_on(conn: Any, sql: str, values: dict[str, Any]) -> bool:
    cursor = await conn.execute(sql, values)
    return bool(cursor.rowcount == 1)


async def mark_administrator_told_on(conn: Any, row: EndRow, holder: str, *, release: bool) -> bool:
    """Set ``administrator_told_at`` on ``conn``, fenced by ``holder`` and the ``administrator`` ``row`` names.

    ``release`` releases the hold with it. ``False`` where the hold is another's or the record
    names another administrator now: nothing written.
    """
    values = {"id": row.id, "holder": holder, "administrator": row.administrator, "release": release}
    return await _fenced_on(conn, _ADMINISTRATOR_TOLD_SQL, values)


async def mark_owner_told_on(conn: Any, end_id: str, holder: str) -> bool:
    """Set ``owner_told_at`` on ``conn`` and release the hold, fenced by ``holder``."""
    return await _fenced_on(conn, _OWNER_TOLD_SQL, {"id": end_id, "holder": holder})


async def release_end_on(conn: Any, end_id: str, holder: str) -> bool:
    """Release the hold on ``conn``, fenced by ``holder``, the record left owed."""
    return await _fenced_on(conn, _RELEASE_SQL, {"id": end_id, "holder": holder})


async def renew_end_hold(end_id: str, holder: str) -> bool:
    """Renew ``holder``'s lease on the record in its own transaction; ``False`` where the hold is not ``holder``'s."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(_RENEW_SQL, {"id": end_id, "holder": holder, "lease": lease_seconds()})
        return bool(cursor.rowcount == 1)


async def take_owed_end(holder: str, passed: list[str]) -> EndRow | None:
    """Take the hold of the oldest lapsed record owed a step or a tell not in ``passed``; ``None`` where none is."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(_TAKE_OWED_SQL, {"holder": holder, "passed": passed, "lease": lease_seconds()})
        values = await cursor.fetchone()
    return None if values is None else _row(values)


__all__ = [
    "EndKind",
    "EndParty",
    "EndRow",
    "KindNames",
    "RevokedConnection",
    "WorksOn",
    "close_end_on",
    "ended_party_on",
    "insert_end_on",
    "mark_administrator_told_on",
    "mark_owner_told_on",
    "open_ends_on",
    "pending_receipts_on",
    "read_end_on",
    "release_end_on",
    "release_pass_claim_on",
    "renew_end_hold",
    "repoint_receipts_on",
    "take_owed_end",
    "works_on_of",
    "write_step_on",
]
