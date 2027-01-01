"""``principal_ends``: one row per ended principal that had something to work on, and the hold its worker keeps on it.

The row's ``works_on`` is what the act works on and ``holders`` what depended on each thing it
removes, both written with the row; ``expired``, ``revoked``, ``removed_with_account``,
``passed``, ``needs_key`` and ``released`` are what each step did, each written by the step that did it in one
write fenced by the worker's hold, or by the close of an act not done. Every write is made on the
connection of the principal guard's transaction it runs under, exclusive or shared; the
completer's take opens its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, Literal, cast

from psycopg import sql
from tai42_contract.access_control.models import PrincipalKind
from tai42_contract.connectors import CONNECTION_KIND
from tai42_contract.sessions import SESSION_KIND
from tai42_contract.tools import ReferenceHolder
from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.ownership.holds import lease_seconds
from tai42_skeleton.sessions.lease_terms import LAPSED, LEASE_AHEAD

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
class RemovedNames(KindNames):
    """The records of one kind an end removes; ``served_names`` the tool names served under each that serves any."""

    served_names: dict[str, list[str]] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        """The JSON form a row keeps."""
        return {**KindNames.as_json(self), "served_names": self.served_names}


@dataclass(frozen=True, slots=True)
class ThingHolders:
    """What depended on one removed thing: the thing's kind key, one-form noun and name, then each holder."""

    kind: str
    noun: str
    name: str
    holders: list[ReferenceHolder]

    def as_json(self) -> dict[str, Any]:
        """The JSON form a row keeps."""
        return {
            "kind": self.kind,
            "noun": self.noun,
            "name": self.name,
            "holders": [holder.model_dump() for holder in self.holders],
        }


@dataclass(frozen=True, slots=True)
class RevokedConnection:
    """A connection the act revoked, with the vendor's answer to the revocation of its grant."""

    name: str
    vendor_revocation: str | None


@dataclass(frozen=True, slots=True)
class WorksOn:
    """What one end works on: sessions to expire, connections to revoke, records to remove, to pass and to release.

    ``release`` names the records shared with the principal by name. ``sandbox`` names the principal's
    command sandbox sessions to end with their disks.
    """

    expire: list[str] = field(default_factory=list)
    revoke: list[str] = field(default_factory=list)
    remove: list[RemovedNames] = field(default_factory=list)
    passes: list[KindNames] = field(default_factory=list)
    release: list[KindNames] = field(default_factory=list)
    sandbox: list[str] = field(default_factory=list)

    def count(self) -> int:
        """How many things the end works on, one that two steps work on counted once."""
        things = {(SESSION_KIND.key, name) for name in self.expire}
        things.update((CONNECTION_KIND.key, name) for name in self.revoke)
        for group in (*self.remove, *self.passes, *self.release):
            things.update((group.kind, name) for name in group.names)
        return len(things) + len(self.sandbox)

    def as_json(self) -> dict[str, Any]:
        """The JSON form a row keeps."""
        return {
            "expire": self.expire,
            "revoke": self.revoke,
            "remove": [group.as_json() for group in self.remove],
            "pass": [group.as_json() for group in self.passes],
            "release": [group.as_json() for group in self.release],
            "sandbox": self.sandbox,
        }


def _kind_names(values: list[dict[str, Any]]) -> list[KindNames]:
    return [KindNames(kind=value["kind"], noun=value["noun"], names=list(value["names"])) for value in values]


def works_on_of(value: dict[str, Any]) -> WorksOn:
    """The :class:`WorksOn` a row's JSON holds."""
    return WorksOn(
        expire=list(value["expire"]),
        revoke=list(value["revoke"]),
        remove=[
            RemovedNames(
                kind=group["kind"],
                noun=group["noun"],
                names=list(group["names"]),
                served_names={name: list(served) for name, served in group["served_names"].items()},
            )
            for group in value["remove"]
        ],
        passes=_kind_names(value["pass"]),
        release=_kind_names(value["release"]),
        sandbox=list(value["sandbox"]),
    )


def _holders_of(values: list[dict[str, Any]]) -> list[ThingHolders]:
    return [
        ThingHolders(
            kind=value["kind"],
            noun=value["noun"],
            name=value["name"],
            holders=[ReferenceHolder.model_validate(holder) for holder in value["holders"]],
        )
        for value in values
    ]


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
    holders: list[ThingHolders]
    expired: list[str]
    revoked: list[RevokedConnection]
    removed_with_account: list[KindNames]
    passed: list[KindNames]
    needs_key: list[str]
    released: list[KindNames]
    written_at: datetime
    done_at: datetime | None
    administrator_told_at: datetime | None
    owner_told_at: datetime | None

    @property
    def self_ended(self) -> bool:
        """Whether the ended principal performed its own end: its readers are the remaining administrators."""
        return self.performed_by == self.principal


_COLUMN_NAMES: Final = (
    "id, principal, principal_name, principal_kind, performed_by, performed_by_name, administrator, "
    "administrator_name, administrator_kind, kind, works_on, holders, expired, revoked, removed_with_account, passed, "
    "needs_key, released, written_at, done_at, administrator_told_at, owner_told_at"
)

_COLUMNS: Final = sql.SQL(_COLUMN_NAMES)

_INSERT_SQL: Final = sql.SQL(
    "INSERT INTO principal_ends (id, principal, principal_name, principal_kind, performed_by, performed_by_name, "
    "administrator, administrator_name, administrator_kind, kind, works_on, holders, holder, lease_until) "
    "VALUES (%(id)s, %(principal)s, %(principal_name)s, %(principal_kind)s, %(performed_by)s, %(performed_by_name)s, "
    "%(administrator)s, %(administrator_name)s, %(administrator_kind)s, %(kind)s, %(works_on)s, %(holders)s, "
    "%(holder)s, {lease_ahead}) RETURNING {columns}"
).format(columns=_COLUMNS, lease_ahead=LEASE_AHEAD)

_REPOINT_SQL: Final = (
    "UPDATE principal_ends SET administrator = %(to)s, administrator_name = %(name)s, administrator_kind = %(kind)s "
    "WHERE administrator = %(principal)s AND administrator_told_at IS NULL"
)

_RECEIPTS_SQL: Final = (
    "SELECT works_on FROM principal_ends WHERE administrator = %(principal)s AND administrator_told_at IS NULL"
)

_OPEN_SQL: Final = sql.SQL(
    "SELECT {columns} FROM principal_ends WHERE principal = %(principal)s AND done_at IS NULL "
    "ORDER BY written_at FOR UPDATE"
).format(columns=_COLUMNS)

_TALLIES: Final = sql.SQL(
    "expired = %(expired)s, revoked = %(revoked)s, removed_with_account = %(removed_with_account)s, "
    "passed = %(passed)s, needs_key = %(needs_key)s, released = %(released)s"
)

# Unfenced: it runs under the guard's exclusive lock, where no step of any record is in flight.
_CLOSE_SQL: Final = sql.SQL(
    "UPDATE principal_ends SET {tallies}, done_at = now(), holder = NULL WHERE id = %(id)s"
).format(tallies=_TALLIES)

_WORKS_ON_SQL: Final = "UPDATE principal_ends SET works_on = %(works_on)s WHERE id = %(id)s"

_NAMES_SQL: Final = "UPDATE principal_ends SET works_on = %(works_on)s, holders = %(holders)s WHERE id = %(id)s"

_READ_SQL: Final = sql.SQL("SELECT {columns} FROM principal_ends WHERE id = %(id)s").format(columns=_COLUMNS)

_ENDED_PARTY_SQL: Final = (
    "SELECT principal, principal_name, principal_kind FROM principal_ends WHERE principal = %(principal)s "
    "ORDER BY written_at DESC LIMIT 1"
)

_STEP_SQL: Final = sql.SQL(
    "UPDATE principal_ends SET {tallies}, "
    "done_at = CASE WHEN %(done)s THEN now() ELSE NULL END, lease_until = {lease_ahead} "
    "WHERE id = %(id)s AND holder = %(holder)s AND done_at IS NULL"
).format(tallies=_TALLIES, lease_ahead=LEASE_AHEAD)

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

_RENEW_SQL: Final = sql.SQL(
    "UPDATE principal_ends SET lease_until = {lease_ahead} WHERE id = %(id)s AND holder = %(holder)s"
).format(lease_ahead=LEASE_AHEAD)

# A record owed: not done; done and its administrator's tell not written while its reader stands enabled
# (the remaining administrators, who stand, for a self-ended principal's); a ``disabled`` record done whose
# principal stands enabled again and is not yet told. The candidates are read off the three partial indexes
# into an array first, so the take never scans the records done and told. One record is taken, the oldest
# not in ``passed``, so a hold is taken only when its record is worked.
_TAKE_OWED_SQL: Final = sql.SQL(
    "UPDATE principal_ends SET holder = %(holder)s, lease_until = {lease_ahead} "
    "WHERE id = (SELECT e.id FROM principal_ends e "
    "WHERE e.id = ANY(ARRAY(SELECT id FROM principal_ends WHERE done_at IS NULL "
    "UNION SELECT id FROM principal_ends WHERE administrator_told_at IS NULL "
    "UNION SELECT id FROM principal_ends WHERE kind = 'disabled' AND owner_told_at IS NULL)) "
    "AND NOT (e.id = ANY(%(passed)s::uuid[])) AND {lapsed} AND (e.done_at IS NULL "
    "OR (e.administrator_told_at IS NULL AND (e.performed_by = e.principal OR EXISTS "
    "(SELECT 1 FROM access_control_principals p WHERE p.user_id = e.administrator AND NOT p.disabled))) "
    "OR (e.kind = 'disabled' AND e.owner_told_at IS NULL AND EXISTS "
    "(SELECT 1 FROM access_control_principals p WHERE p.user_id = e.principal AND NOT p.disabled))) "
    "ORDER BY e.written_at LIMIT 1 FOR UPDATE OF e SKIP LOCKED) RETURNING {columns}"
).format(columns=_COLUMNS, lease_ahead=LEASE_AHEAD, lapsed=LAPSED)


def _row(values: tuple[Any, ...]) -> EndRow:
    named = dict(zip((column.strip() for column in _COLUMN_NAMES.split(",")), values, strict=True))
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
        holders=_holders_of(named["holders"]),
        expired=list(named["expired"]),
        revoked=[
            RevokedConnection(name=item["name"], vendor_revocation=item["vendor_revocation"])
            for item in named["revoked"]
        ],
        removed_with_account=_kind_names(named["removed_with_account"]),
        passed=_kind_names(named["passed"]),
        needs_key=list(named["needs_key"]),
        released=_kind_names(named["released"]),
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
    holders: list[ThingHolders],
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
                "holders": Json([thing.as_json() for thing in holders]),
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
        works_on = replace(row.works_on, passes=kept)
        async with conn.cursor() as cursor:
            await cursor.execute(_WORKS_ON_SQL, {"id": row.id, "works_on": Json(works_on.as_json())})


async def move_name_in_open_ends_on(conn: Any, principal: str, kind: str, name: str, new_name: str) -> None:
    """Rename ``kind``'s record ``name``, ``principal``'s own, to ``new_name`` in each end of theirs not done.

    Written on ``conn``'s transaction. What an end removes, what it passes and what depended on the
    record follow it; the tool names served under it are tools' names and stay.
    """

    def moved(other: str) -> str:
        return new_name if other == name else other

    for row in await open_ends_on(conn, principal):
        works_on = replace(
            row.works_on,
            remove=[
                replace(
                    group,
                    names=[moved(other) for other in group.names],
                    served_names={moved(other): served for other, served in group.served_names.items()},
                )
                if group.kind == kind
                else group
                for group in row.works_on.remove
            ],
            passes=[
                replace(group, names=[moved(other) for other in group.names]) if group.kind == kind else group
                for group in row.works_on.passes
            ],
        )
        holders = [replace(thing, name=moved(thing.name)) if thing.kind == kind else thing for thing in row.holders]
        if (works_on, holders) == (row.works_on, row.holders):
            continue
        async with conn.cursor() as cursor:
            await cursor.execute(
                _NAMES_SQL,
                {
                    "id": row.id,
                    "works_on": Json(works_on.as_json()),
                    "holders": Json([thing.as_json() for thing in holders]),
                },
            )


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
        "released": Json([group.as_json() for group in row.released]),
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
    "RemovedNames",
    "RevokedConnection",
    "ThingHolders",
    "WorksOn",
    "close_end_on",
    "ended_party_on",
    "insert_end_on",
    "mark_administrator_told_on",
    "mark_owner_told_on",
    "move_name_in_open_ends_on",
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
