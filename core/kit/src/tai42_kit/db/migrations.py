"""Flyway-model migration runner.

A *component* is one named schema chain (the core skeleton, or a table-owning
plugin identified by its distribution name). Its migrations are the files named
``NNNN_short_name.sql`` or ``NNNN_short_name.py`` in a packaged directory, ordered by
the zero-padded numeric prefix. A ``.sql`` file is run as one SQL text; a ``.py`` file
defines one coroutine, ``run``, called with the runner's connection: the one connection of
its database, which every later file and chain of that database in the run uses after it,
so a file that wants a row shape or a loader of its own asks its own cursor for it
(``conn.cursor(row_factory=...)``) and leaves the connection as it got it. There are no
down-migrations: chains roll forward only.

Applying a chain: discover its files, read the versions already recorded in the
per-database ``tai_schema_history`` table, verify every recorded version still has
its file and every recorded ``.sql`` file is unchanged (a checksum change on an applied
version means the chain was rewritten — a hard error, never a silent re-run; a ``.py``
file's checksum is recorded and compared with nothing), then run each pending file in
its own transaction, recording its history row in that same transaction so the file and
its record commit or roll back together. What a ``.py`` file commits on a connection it
opened itself is outside that transaction.

Concurrency and identity invariants:

- The advisory lock that serialises concurrent runners is SESSION-scoped, so the
  runner pins ONE connection for the whole run and executes the lock and every
  per-file transaction on that same held connection. A pool-checkout-per-file
  design would make the lock protect nothing.
- That connection applies without the database's ``statement_timeout``: a runner waiting
  for the lock waits out the holder's whole run, and a file takes as long as it needs.
- Entries are grouped by resolved DSN: each database gets its own history table
  and its own lock, so a component pointed at a different Postgres (via its own
  ``*_PG_*`` override) is migrated there, not on the default database.

Each file runs inside its own transaction, so statements that cannot run inside a
transaction (``CREATE INDEX CONCURRENTLY``, some ``ALTER TYPE … ADD VALUE``) are
unsupported.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.resources.abc import Traversable
from itertools import pairwise
from types import ModuleType
from typing import Final, LiteralString, cast

import psycopg
from psycopg import AsyncConnection
from psycopg.errors import UndefinedTable
from tai42_contract.errors import CallerFacingError

from tai42_kit.clients.impl.postgres import _pool_owner, pinned_connection
from tai42_kit.clients.settings import PostgresConnectionSettings
from tai42_kit.utils.error_text import named_error_text

logger = logging.getLogger(__name__)

# One session-scoped advisory lock guards every migration run against a database,
# so two racing replicas serialise (one waits) rather than both applying. The key
# is the 8 ASCII bytes "tai_migr" as a bigint. Session- and transaction-scoped
# advisory locks share one key space per database, so every other single-bigint
# advisory key a deployment takes against the same database must differ from it.
MIGRATION_LOCK_KEY: Final = 0x7461695F6D696772  # "tai_migr"

# The per-database history table. Created idempotently in the apply path ALONE
# (``apply_migrations``, under the DDL-owning identity and the advisory lock) —
# never by a read-only caller, so ``migration_status`` and the boot gate run under
# a lesser-privileged role that owns neither the table nor CREATE on the schema.
# ``GRANT SELECT … TO PUBLIC`` lets that lesser-privileged connection read chain
# state without the DDL-owning identity — the table holds no secrets.
_HISTORY_DDL: LiteralString = """
CREATE TABLE IF NOT EXISTS tai_schema_history (
    component text NOT NULL,
    version integer NOT NULL,
    name text NOT NULL,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (component, version)
);
GRANT SELECT ON tai_schema_history TO PUBLIC;
"""

# ``NNNN_short_name.sql`` or ``NNNN_short_name.py`` — one or more leading digits, an
# underscore, a non-empty name, the suffix. A ``.sql`` file that does not match is a
# loud error; a ``.py`` file that does not (``__init__.py``, a helper) is no migration.
_FILENAME_RE = re.compile(r"^(\d+)_(.+)\.(?:sql|py)$")


class MigrationError(Exception):
    """Base class for every migration-runner failure."""


class MigrationDiscoveryError(MigrationError, CallerFacingError):
    """A migrations directory is missing or holds a malformed / duplicate file."""


class ChecksumMismatchError(MigrationError, CallerFacingError):
    """An already-applied version has no matching file in the chain.

    Its ``.sql`` file changed (the chain was rewritten), or this version of the code has none (the
    database is ahead of the code): the applied schema and the source have diverged, so
    continuing could apply the wrong change on top of the wrong state. Recovery is an explicit
    operator decision, never automatic.
    """


class SchemaOutOfDateError(MigrationError, CallerFacingError):
    """A schema-owning component has pending migrations or a checksum mismatch.

    A boot gate refuses to start the process. Raised by :func:`assert_chain_applied`
    from the non-raising :func:`migration_status` verdict; recovery is the caller's
    supplied remediation (kit hard-codes no CLI verb).
    """


@dataclass(frozen=True)
class MigrationScript:
    """One discovered migration file, with its content and checksum.

    ``sql`` is the file's text: SQL, or the Python source of a ``.py`` file.
    """

    version: int
    name: str
    filename: str
    checksum: str
    sql: str

    @property
    def is_python(self) -> bool:
        """True for a ``.py`` file, False for a ``.sql`` one."""
        return self.filename.endswith(".py")


@dataclass(frozen=True)
class MigrationEntry:
    """A chain to run: a component name, its packaged migrations directory, and its DB settings.

    The settings are the DDL-privileged connection settings for the database the chain targets.
    """

    component: str
    migrations_dir: Traversable
    settings: PostgresConnectionSettings


@dataclass(frozen=True)
class AppliedMigration:
    """One outcome per file applied during a run."""

    component: str
    version: int
    name: str
    checksum: str


@dataclass(frozen=True)
class ChecksumMismatch:
    """A recorded version whose ``.sql`` file changed, or whose file disappeared.

    ``current_checksum`` differs when the file changed, or is ``None`` when the running code has
    no such file: the database is ahead of the code.
    """

    component: str
    version: int
    name: str
    recorded_checksum: str
    current_checksum: str | None


@dataclass(frozen=True)
class ComponentStatus:
    """Non-raising verdict for one component: what is applied, what is pending, and any integrity mismatch.

    Consumed by ``tai db status`` and boot gates.
    """

    component: str
    applied_versions: tuple[int, ...]
    pending: tuple[MigrationScript, ...]
    mismatches: tuple[ChecksumMismatch, ...]

    @property
    def is_up_to_date(self) -> bool:
        """True only when nothing is pending and no recorded version has diverged."""
        return not self.pending and not self.mismatches


def discover_migrations(migrations_dir: Traversable) -> list[MigrationScript]:
    """Return the chain in ``migrations_dir`` ordered by version.

    Reads every ``NNNN_short_name.sql`` and ``NNNN_short_name.py`` file and computes a
    SHA-256 of its bytes; no code of a ``.py`` file runs. Any other entry that is not
    a ``.sql`` file is passed over. Raises :class:`MigrationDiscoveryError` if the
    directory is absent, a ``.sql`` file is misnamed, or two files claim the same version.
    """
    if not migrations_dir.is_dir():
        raise MigrationDiscoveryError(f"migrations directory not found: {migrations_dir}")

    scripts: list[MigrationScript] = []
    for child in migrations_dir.iterdir():
        if not child.is_file():
            continue
        match = _FILENAME_RE.match(child.name)
        if match is None:
            if not child.name.endswith(".sql"):
                continue
            raise MigrationDiscoveryError(
                f"migration file {child.name!r} does not match the required 'NNNN_short_name.sql' form"
            )
        data = child.read_bytes()
        scripts.append(
            MigrationScript(
                version=int(match.group(1)),
                name=match.group(2),
                filename=child.name,
                checksum=hashlib.sha256(data).hexdigest(),
                sql=data.decode("utf-8"),
            )
        )

    scripts.sort(key=lambda s: s.version)
    for earlier, later in pairwise(scripts):
        if earlier.version == later.version:
            raise MigrationDiscoveryError(
                f"duplicate migration version {later.version} ({earlier.filename!r} and {later.filename!r})"
            )
    return scripts


def _reconcile(
    component: str,
    scripts: Sequence[MigrationScript],
    applied: dict[int, tuple[str, str]],
) -> tuple[tuple[MigrationScript, ...], tuple[ChecksumMismatch, ...]]:
    """Split a chain against the recorded history into (pending, mismatches).

    ``applied`` maps a recorded version to its ``(name, checksum)``. A recorded
    version whose current ``.sql`` file changed, or whose file is now absent, is a mismatch.
    """
    by_version = {s.version: s for s in scripts}
    mismatches: list[ChecksumMismatch] = []
    for version, (name, checksum) in sorted(applied.items()):
        script = by_version.get(version)
        if script is None:
            mismatches.append(ChecksumMismatch(component, version, name, checksum, None))
        elif not script.is_python and script.checksum != checksum:
            mismatches.append(ChecksumMismatch(component, version, name, checksum, script.checksum))
    pending = tuple(s for s in scripts if s.version not in applied)
    return pending, tuple(mismatches)


async def _read_history(conn: AsyncConnection, component: str) -> dict[int, tuple[str, str]]:
    try:
        cur = await conn.execute(
            "SELECT version, name, checksum FROM tai_schema_history WHERE component = %s",
            (component,),
        )
        rows = await cur.fetchall()
    except UndefinedTable:
        # A never-migrated database has no ``tai_schema_history`` table yet. That is
        # not an error to a reader: the component is simply fully pending. Creating
        # the table is the apply path's job alone (it owns the DDL identity and the
        # lock), so a read-only role that cannot CREATE reports cleanly instead of
        # crashing. The caller runs autocommit, so the failed SELECT poisons nothing.
        return {}
    return {int(version): (name, checksum) for version, name, checksum in rows}


def _file_failure(component: str, script: MigrationScript, reason: str) -> MigrationError:
    return MigrationError(f"component {component!r} migration {script.filename} failed: {reason}")


async def _run_python(conn: AsyncConnection, entry: MigrationEntry, script: MigrationScript) -> None:
    """Load a ``.py`` file from its text as a module of its own and await its ``run`` with ``conn``."""
    module = ModuleType(f"{entry.component}/{script.filename}")
    module.__file__ = str(entry.migrations_dir / script.filename)
    module.__package__ = ""
    # A dataclass resolves postponed annotations through its module's entry here.
    sys.modules[module.__name__] = module
    try:
        code = compile(script.sql, module.__file__, "exec", dont_inherit=True)
        exec(code, module.__dict__)  # noqa: S102 - a migration file the component's own package ships
        await module.run(conn)
    finally:
        sys.modules.pop(module.__name__, None)


async def _apply_component(conn: AsyncConnection, entry: MigrationEntry) -> list[AppliedMigration]:
    scripts = discover_migrations(entry.migrations_dir)
    applied = await _read_history(conn, entry.component)
    pending, mismatches = _reconcile(entry.component, scripts, applied)
    if mismatches:
        first = mismatches[0]
        subject = f"component {entry.component!r} version {first.version} ({first.name!r})"
        if first.current_checksum is None:
            raise ChecksumMismatchError(
                f"{subject} is applied but absent from this version; the database is ahead of the code"
            )
        raise ChecksumMismatchError(
            f"{subject} was applied with checksum {first.recorded_checksum} but is now {first.current_checksum}; "
            "the chain has been rewritten"
        )

    if applied and pending:
        # A pending version below the highest already-applied one is a back-inserted
        # migration: applying it now would run out of order (after later versions
        # already landed), so the applied schema would never match a from-scratch
        # replay. A schema-mutating runner refuses this loudly, like a tamper — only
        # the non-raising ``migration_status`` still reports it as plain pending data.
        max_applied = max(applied)
        out_of_order = [script for script in pending if script.version < max_applied]
        if out_of_order:
            versions = ", ".join(script.filename for script in out_of_order)
            raise MigrationError(
                f"component {entry.component!r} has pending migration(s) {versions} below the highest applied "
                f"version {max_applied}; a back-inserted / out-of-order migration cannot be applied after later "
                "ones — the chain must roll strictly forward"
            )

    outcomes: list[AppliedMigration] = []
    for script in pending:
        try:
            async with conn.transaction():
                if script.is_python:
                    # Caught inside the transaction, which would swallow a psycopg ``Rollback``
                    # and let the file pass for applied.
                    try:
                        await _run_python(conn, entry, script)
                    except Exception as exc:
                        raise _file_failure(entry.component, script, named_error_text(exc)) from exc
                else:
                    # ``script.sql`` is packaged, trusted schema text (never user input), so
                    # it is a valid literal query; the cast satisfies psycopg's LiteralString
                    # guard, which exists to catch injected dynamic SQL.
                    await conn.execute(cast(LiteralString, script.sql))
                await conn.execute(
                    "INSERT INTO tai_schema_history (component, version, name, checksum) VALUES (%s, %s, %s, %s)",
                    (entry.component, script.version, script.name, script.checksum),
                )
        except psycopg.Error as exc:
            raise _file_failure(entry.component, script, str(exc)) from exc
        outcomes.append(AppliedMigration(entry.component, script.version, script.name, script.checksum))
    return outcomes


def _group_by_dsn(entries: Sequence[MigrationEntry]) -> list[list[MigrationEntry]]:
    """Group entries by resolved DSN, preserving first-seen order.

    Each group shares one connection, one history table, and one lock.
    """
    groups: dict[str, list[MigrationEntry]] = {}
    for entry in entries:
        groups.setdefault(entry.settings.pg_dsn, []).append(entry)
    return list(groups.values())


def _database_text(settings: PostgresConnectionSettings) -> str:
    """The database ``settings`` connect to, credential-free: its name and its address."""
    name = _pool_owner(settings.model_config.get("env_prefix"))
    return f"database {name!r} at {settings.pg_host}:{settings.pg_port}/{settings.pg_db}"


@asynccontextmanager
async def _connection(settings: PostgresConnectionSettings) -> AsyncIterator[AsyncConnection]:
    """One pinned autocommit connection; a failed connect keeps its error class and names the database it was for."""
    connected = False
    try:
        async with pinned_connection(settings) as conn:
            connected = True
            await conn.set_autocommit(True)
            yield conn
    except psycopg.OperationalError as exc:
        if connected:
            raise
        raise type(exc)(f"could not connect to Postgres {_database_text(settings)}: {exc}") from exc


async def _acquire_lock(conn: AsyncConnection) -> None:
    # Blocking (not ``try``): a second runner waits for the first rather than
    # failing, so a rollout with two replicas resolves to one-applies/one-no-ops.
    await conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))


async def _release_lock(conn: AsyncConnection) -> None:
    try:
        await conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
    except Exception:
        # The polite release; closing the pinned connection is the real guarantee,
        # so a failure here (e.g. a connection already gone) is logged, not raised
        # over the run's own outcome.
        logger.warning("migrations: advisory unlock failed; connection close releases the lock", exc_info=True)


async def apply_migrations(entries: Sequence[MigrationEntry]) -> list[AppliedMigration]:
    """Apply every pending migration across ``entries``, returning one outcome per file applied.

    Entries are grouped by database; each group runs under its own session-scoped
    advisory lock on a single pinned connection, creating its ``tai_schema_history``
    table if absent. A checksum mismatch on any component raises
    :class:`ChecksumMismatchError` before that group applies anything further; a database
    error of a file, and any error of a ``.py`` file, raises :class:`MigrationError` naming
    the component and the file. A failed connect raises the driver's own error class, naming the database.
    """
    results: list[AppliedMigration] = []
    for group in _group_by_dsn(entries):
        async with _connection(group[0].settings) as conn:
            await conn.execute("SET statement_timeout = 0")
            await _acquire_lock(conn)
            try:
                await conn.execute(_HISTORY_DDL)
                for entry in group:
                    results.extend(await _apply_component(conn, entry))
            finally:
                await _release_lock(conn)
    return results


async def migration_status(entries: Sequence[MigrationEntry]) -> list[ComponentStatus]:
    """Report applied/pending/mismatch state per entry without applying or writing anything.

    Returns one :class:`ComponentStatus` per input entry, in input order.

    Purely READ-ONLY: it issues NO DDL, so it runs under a lesser-privileged role
    that owns neither the history table nor CREATE on the schema (a boot gate reads
    through the feature's own store connection). A never-migrated database — no
    ``tai_schema_history`` table yet — reports every component fully pending rather
    than trying to create it. Never raises on a mismatch: the verdict is returned as
    data for ``tai db status`` and boot gates to render. A failed connect raises the
    driver's own error class, naming the database.

    Entries are grouped by resolved DSN for connection efficiency (one connection
    per database), but each entry gets its OWN status mapped back to its input
    position — two entries with the same component name but different DSNs are never
    collapsed, so a stale one can never be masked by an up-to-date sibling.
    """
    by_dsn: dict[str, list[int]] = {}
    for index, entry in enumerate(entries):
        by_dsn.setdefault(entry.settings.pg_dsn, []).append(index)

    statuses: dict[int, ComponentStatus] = {}
    for indices in by_dsn.values():
        async with _connection(entries[indices[0]].settings) as conn:
            for index in indices:
                entry = entries[index]
                scripts = discover_migrations(entry.migrations_dir)
                applied = await _read_history(conn, entry.component)
                pending, mismatches = _reconcile(entry.component, scripts, applied)
                statuses[index] = ComponentStatus(
                    component=entry.component,
                    applied_versions=tuple(sorted(applied)),
                    pending=pending,
                    mismatches=mismatches,
                )
    return [statuses[index] for index in range(len(entries))]


def out_of_date_text(statuses: Sequence[ComponentStatus]) -> str:
    """Each component of ``statuses`` with its causes, ``|``-joined: pending, changed file, database ahead of the code.

    ``statuses`` are out-of-date verdicts. The text names no fix; the caller does.
    """
    parts: list[str] = []
    for status in statuses:
        changed = [str(mismatch.version) for mismatch in status.mismatches if mismatch.current_checksum is not None]
        ahead = [str(mismatch.version) for mismatch in status.mismatches if mismatch.current_checksum is None]
        segments: list[str] = []
        if status.pending:
            pending = ", ".join(script.filename for script in status.pending)
            segments.append(f"{len(status.pending)} pending ({pending})")
        if changed:
            segments.append(f"checksum mismatch on version(s) {', '.join(changed)}")
        if ahead:
            segments.append(
                f"version(s) {', '.join(ahead)} applied but absent from this version, "
                "so the database is ahead of the code"
            )
        parts.append(f"{status.component}: {'; '.join(segments)}")
    return " | ".join(parts)


async def assert_chain_applied(entries: Sequence[MigrationEntry], *, remediation: str) -> None:
    """Refuse to proceed unless every chain in ``entries`` is fully applied.

    The shared boot-gate primitive: reads state via :func:`migration_status` (which
    never raises on a mismatch — the verdict comes back as data) and, if any entry is
    not up to date, raises :class:`SchemaOutOfDateError` rendering the stale detail
    followed by the caller-supplied ``remediation`` sentence. Kit renders no CLI verb
    of its own — the CLI-facing caller owns the fix wording. A connection failure
    (unreachable / unconfigured Postgres) propagates as itself, so a broken gate is
    never mistaken for a clean one.
    """
    statuses = await migration_status(entries)
    stale = [status for status in statuses if not status.is_up_to_date]
    if not stale:
        return
    raise SchemaOutOfDateError(
        f"database schema is out of date — refusing to start: {out_of_date_text(stale)}. {remediation}"
    )
