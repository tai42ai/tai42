"""The per-person overrides: one row of ``person_limits`` per person, in the skeleton database."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Final, Protocol

from psycopg import AsyncConnection, AsyncCursor
from psycopg.rows import TupleRow
from pydantic import BaseModel, ConfigDict, Field
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_configured, component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT, not_configured_message
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.limits.defaults import LIFETIME_SECONDS_MAX, EnvironmentReach, NetworkReach

#: The largest value a limit's column holds (a ``BIGINT``).
LIMIT_VALUE_MAX: Final = 2**63 - 1


class PersonLimitsOverride(BaseModel):
    """A person's override of the per-person settings; a field left ``None`` falls to the deployment default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_open_sessions: int | None = Field(default=None, gt=0, le=LIMIT_VALUE_MAX)
    max_agents: int | None = Field(default=None, gt=0, le=LIMIT_VALUE_MAX)
    max_lifetime_seconds: int | None = Field(default=None, gt=0, le=LIFETIME_SECONDS_MAX)
    network_reach: NetworkReach | None = None
    environment_reach: EnvironmentReach | None = None
    share_with_everyone: bool | None = None
    max_publications: int | None = Field(default=None, gt=0, le=LIMIT_VALUE_MAX)
    max_apps: int | None = Field(default=None, gt=0, le=LIMIT_VALUE_MAX)
    max_publication_version_bytes: int | None = Field(default=None, gt=0, le=LIMIT_VALUE_MAX)
    publish_not_live: bool | None = None


#: The override's fields, in the order the statements below name the table's columns.
OVERRIDE_FIELDS: Final = tuple(PersonLimitsOverride.model_fields)

_COLUMNS: Final = (
    "max_open_sessions, max_agents, max_lifetime_seconds, network_reach, environment_reach, share_with_everyone, "
    "max_publications, max_apps, max_publication_version_bytes, publish_not_live"
)

_SELECT_ROW: Final = f"SELECT {_COLUMNS} FROM person_limits WHERE person = %s"  # noqa: S608 constant column list, not user input

_SELECT_ROWS: Final = f"SELECT person, {_COLUMNS} FROM person_limits ORDER BY person"  # noqa: S608 constant column list, not user input

# The update locks a standing row and changes nothing of it; a row removed while the statement waits
# for it is inserted again, so the statement always answers a row its transaction holds.
_CLAIM_ROW: Final = (
    "INSERT INTO person_limits (person) VALUES (%s) "  # noqa: S608 constant column list, not user input
    f"ON CONFLICT (person) DO UPDATE SET person = EXCLUDED.person RETURNING {_COLUMNS}"
)

_DELETE_ROW: Final = "DELETE FROM person_limits WHERE person = %s"


class HeldPersonLimits(Protocol):
    """A person's override locked through a ``held`` block, as it stood when locked; its write."""

    override: PersonLimitsOverride

    async def put(self, override: PersonLimitsOverride) -> None:
        """Replace the person's override with ``override``, landed at the block's exit."""
        ...


class PersonLimitsStore(Protocol):
    """The per-person overrides, keyed by the person."""

    async def get(self, person: str) -> PersonLimitsOverride:
        """``person``'s override; empty where the person has none."""
        ...

    async def all_overrides(self) -> dict[str, PersonLimitsOverride]:
        """Every person's override, keyed by the person, in person order."""
        ...

    def held(self, person: str) -> AbstractAsyncContextManager[HeldPersonLimits]:
        """Lock ``person``'s override through the block, so two writes of one person land one after the other.

        A block that raises lands nothing.
        """
        ...

    async def remove(self, person: str, *, conn: AsyncConnection[TupleRow] | None = None) -> None:
        """Delete ``person``'s override; a person with none: nothing done.

        With ``conn`` the delete joins the caller's transaction on it.
        """
        ...


def _override_of(row: Sequence[object] | None) -> PersonLimitsOverride:
    if row is None:
        return PersonLimitsOverride()
    return PersonLimitsOverride.model_validate(dict(zip(OVERRIDE_FIELDS, row, strict=True)))


class _PostgresHeldPersonLimits:
    """The row a :meth:`PostgresPersonLimits.held` block locked, written on its cursor."""

    def __init__(self, cur: AsyncCursor[TupleRow], person: str, override: PersonLimitsOverride) -> None:
        self._cur = cur
        self._person = person
        self.override = override

    async def put(self, override: PersonLimitsOverride) -> None:
        """Write ``override`` over the locked row; an override with no field set removes the row."""
        values = override.model_dump()
        if all(value is None for value in values.values()):
            await self._cur.execute(_DELETE_ROW, (self._person,))
            return
        await self._cur.execute(
            "UPDATE person_limits SET max_open_sessions = %s, max_agents = %s, max_lifetime_seconds = %s, "
            "network_reach = %s, environment_reach = %s, share_with_everyone = %s, max_publications = %s, "
            "max_apps = %s, max_publication_version_bytes = %s, publish_not_live = %s WHERE person = %s",
            (*(values[field] for field in OVERRIDE_FIELDS), self._person),
        )


class PostgresPersonLimits:
    """The per-person overrides as rows of ``person_limits`` on the skeleton pool."""

    async def get(self, person: str) -> PersonLimitsOverride:
        """``person``'s override, in one read; empty where the person has none."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(_SELECT_ROW, (person,))
            return _override_of(await cur.fetchone())

    async def all_overrides(self) -> dict[str, PersonLimitsOverride]:
        """Every person's override, keyed by the person, in person order."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(_SELECT_ROWS)
            return {person: _override_of(columns) for person, *columns in await cur.fetchall()}

    @asynccontextmanager
    async def held(self, person: str) -> AsyncIterator[HeldPersonLimits]:
        """Lock ``person``'s row, claiming an empty one where none stands, through one transaction.

        The claimed row is the lock a first write of a person takes; a block that raises rolls the
        claim back with its writes.
        """
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await cur.execute(_CLAIM_ROW, (person,))
            yield _PostgresHeldPersonLimits(cur, person, _override_of(await cur.fetchone()))

    async def remove(self, person: str, *, conn: AsyncConnection[TupleRow] | None = None) -> None:
        """Delete ``person``'s row; a person with none: nothing done.

        With ``conn`` the delete joins the caller's transaction on it; without, it runs on its own connection.
        """
        if conn is not None:
            await conn.execute(_DELETE_ROW, (person,))
            return
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as own,
        ):
            await own.execute(_DELETE_ROW, (person,))


_STORE: Final = PostgresPersonLimits()

_NOT_CONFIGURED_NOUN = "per-person settings store"


def person_limits_store() -> PersonLimitsStore:
    """The per-person overrides' store; a deploy with no skeleton database has none (a ``501``)."""
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(not_configured_message(_NOT_CONFIGURED_NOUN))
    return _STORE


__all__ = [
    "LIMIT_VALUE_MAX",
    "OVERRIDE_FIELDS",
    "HeldPersonLimits",
    "PersonLimitsOverride",
    "PersonLimitsStore",
    "PostgresPersonLimits",
    "person_limits_store",
]
