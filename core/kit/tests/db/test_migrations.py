"""The migration runner: file discovery/ordering/checksums, the pinned-connection
apply loop, per-file transactions, the session-scoped advisory lock, checksum
integrity, and multi-DSN grouping.

No real Postgres is opened. The kit's ``pinned_connection`` seam is the injection
point: a fake in-process cluster maps each resolved DSN to a fake database (its own
history rows and one shared advisory lock across connections, so concurrent runners
serialise exactly as two sessions would). The live-Postgres replay of real chains
is the e2e harness's job.
"""

import asyncio
import hashlib
import sys
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege, QueryCanceled, UndefinedTable
from psycopg.rows import dict_row, tuple_row
from psycopg_pool import PoolTimeout
from pydantic import SecretStr

from tai42_kit.clients.settings import PostgresConnectionSettings
from tai42_kit.db import database_settings, migrations
from tai42_kit.db.migrations import (
    ChecksumMismatchError,
    MigrationDiscoveryError,
    MigrationEntry,
    MigrationError,
    SchemaOutOfDateError,
    apply_migrations,
    assert_chain_applied,
    discover_migrations,
    migration_status,
)

# A migration file whose DDL the fake connection raises on — lets a test drive a
# mid-file failure and assert the per-file transaction rolled the history row back.
_BOOM = "-- BOOM"

# A migration file the fake database refuses with an error of its own.
_DENIED = "-- DENIED"

# A migration file that runs longer than :data:`_SHORT_TIMEOUT` on the fake connection.
_SLOW = "-- SLOW"
_SHORT_TIMEOUT = 0.05
_SLOW_SECONDS = 0.2

# A Python file: one statement on the runner's connection.
_STEP = """\
async def run(conn) -> None:
    await conn.execute("CREATE TABLE b();")
"""


# --------------------------------------------------------------------------- #
# Fake Postgres cluster                                                        #
# --------------------------------------------------------------------------- #
_HISTORY_COLUMNS = ("version", "name", "checksum")


class _FakeDb:
    def __init__(self) -> None:
        self.history: list[tuple[str, int, str, str]] = []
        self.applied_ddl: list[str] = []
        self.history_table_created = False
        self.fail_unlock = False
        self.lock = asyncio.Lock()


class _FakeCursor:
    def __init__(self, rows: list[Any], conn: "_FakeConnection | None" = None) -> None:
        self._rows = rows
        self._conn = conn

    async def __aenter__(self) -> "_FakeCursor":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, sql: str, params: tuple | None = None) -> "_FakeCursor":
        assert self._conn is not None
        self._rows = await self._conn.run(sql, params)
        return self

    async def fetchall(self) -> list[Any]:
        return self._rows


class _FakeTransaction:
    def __init__(self, db: _FakeDb) -> None:
        self._db = db

    async def __aenter__(self) -> "_FakeTransaction":
        self._history_len = len(self._db.history)
        self._ddl_len = len(self._db.applied_ddl)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            del self._db.history[self._history_len :]
            del self._db.applied_ddl[self._ddl_len :]
        # psycopg ends a block left by its own ``Rollback`` as if nothing was raised.
        return isinstance(exc, psycopg.Rollback)


class _FakeConnection:
    def __init__(self, db: _FakeDb, statement_timeout: float = 60) -> None:
        self._db = db
        self.autocommit = False
        self.row_factory: Any = tuple_row
        # Seconds, as the DSN sets it for the session; 0 lifts it.
        self._statement_timeout = statement_timeout

    async def _within_statement_timeout(self, statement: Awaitable[object]) -> None:
        try:
            await asyncio.wait_for(statement, self._statement_timeout or None)
        except TimeoutError:
            raise QueryCanceled("canceling statement due to statement timeout") from None

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self._db)

    def cursor(self, *, row_factory: Any) -> _FakeCursor:
        assert row_factory is tuple_row
        return _FakeCursor([], self)

    async def execute(self, sql: str, params: tuple | None = None) -> _FakeCursor:
        rows = await self.run(sql, params)
        return _FakeCursor(
            [dict(zip(_HISTORY_COLUMNS, row, strict=False)) for row in rows] if self.row_factory is dict_row else rows
        )

    async def run(self, sql: str, params: tuple | None) -> list[tuple]:
        text = " ".join(sql.split())
        upper = text.upper()
        if upper == "SET STATEMENT_TIMEOUT = 0":
            self._statement_timeout = 0
            return []
        if "PG_ADVISORY_LOCK" in upper:
            await self._within_statement_timeout(self._db.lock.acquire())
            return [(True,)]
        if "PG_ADVISORY_UNLOCK" in upper:
            if self._db.fail_unlock:
                raise RuntimeError("advisory unlock boom")
            self._db.lock.release()
            return [(True,)]
        if upper.startswith("CREATE TABLE") and "TAI_SCHEMA_HISTORY" in upper:
            self._db.history_table_created = True
            return []
        if upper.startswith("SELECT VERSION, NAME, CHECKSUM FROM TAI_SCHEMA_HISTORY"):
            assert params is not None
            if not self._db.history_table_created:
                # A never-migrated database: the table does not exist. Postgres raises
                # UndefinedTable (SQLSTATE 42P01); the reader must treat it as empty.
                raise UndefinedTable('relation "tai_schema_history" does not exist')
            component = params[0]
            return [(v, n, c) for (comp, v, n, c) in self._db.history if comp == component]
        if upper.startswith("INSERT INTO TAI_SCHEMA_HISTORY"):
            assert params is not None
            self._db.history.append((params[0], params[1], params[2], params[3]))
            return []
        # A migration file's own DDL.
        if text.strip() == _BOOM:
            raise RuntimeError("migration DDL failed")
        if text.strip() == _DENIED:
            raise InsufficientPrivilege("permission denied for schema public")
        if text.strip() == _SLOW:
            await self._within_statement_timeout(asyncio.sleep(_SLOW_SECONDS))
        self._db.applied_ddl.append(text)
        return []


class _FakeCluster:
    def __init__(self) -> None:
        self.dbs: dict[str, _FakeDb] = {}
        # The database whose connect raises ``refusal``, when one is set.
        self.refused_db: str | None = None
        self.refusal: psycopg.OperationalError | None = None

    def db_for(self, settings: PostgresConnectionSettings) -> _FakeDb:
        return self.dbs.setdefault(settings.pg_dsn, _FakeDb())

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cluster = self

        @asynccontextmanager
        async def fake_pinned(settings: PostgresConnectionSettings):
            if cluster.refusal is not None and settings.pg_db == cluster.refused_db:
                raise cluster.refusal
            yield _FakeConnection(cluster.db_for(settings), settings.pg_statement_timeout_seconds)

        monkeypatch.setattr(migrations, "pinned_connection", fake_pinned)


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #
def _settings(db: str = "db1", host: str = "h1", statement_timeout: float = 60) -> PostgresConnectionSettings:
    return PostgresConnectionSettings(
        pg_host=host, pg_db=db, pg_password=SecretStr("pw"), pg_statement_timeout_seconds=statement_timeout
    )


def _write_chain(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        (root / name).write_text(body)
    return root


def _seed(db: _FakeDb, component: str, version: int, name: str, checksum: str) -> None:
    # Seeded history implies the table exists (rows cannot exist without it).
    db.history_table_created = True
    db.history.append((component, version, name, checksum))


def _checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Discovery                                                                    #
# --------------------------------------------------------------------------- #
def test_discover_orders_by_version_and_checksums(tmp_path: Path) -> None:
    root = _write_chain(
        tmp_path / "m",
        {
            "0002_second.sql": "SELECT 2;",
            "0001_first.sql": "SELECT 1;",
            "0010_tenth.sql": "SELECT 10;",
            "notes.txt": "ignored",
        },
    )
    scripts = discover_migrations(root)
    assert [s.version for s in scripts] == [1, 2, 10]
    assert [s.name for s in scripts] == ["first", "second", "tenth"]
    assert scripts[0].checksum == _checksum("SELECT 1;")
    assert scripts[0].sql == "SELECT 1;"


def test_discover_rejects_malformed_filename(tmp_path: Path) -> None:
    root = _write_chain(tmp_path / "m", {"baseline.sql": "SELECT 1;"})
    with pytest.raises(MigrationDiscoveryError, match="NNNN_short_name"):
        discover_migrations(root)


def test_discover_rejects_duplicate_version(tmp_path: Path) -> None:
    root = _write_chain(tmp_path / "m", {"0001_a.sql": "SELECT 1;", "0001_b.sql": "SELECT 2;"})
    with pytest.raises(MigrationDiscoveryError, match="duplicate migration version 1"):
        discover_migrations(root)


def test_discover_takes_both_forms_and_passes_over_a_python_file_of_another_shape(tmp_path: Path) -> None:
    root = _write_chain(
        tmp_path / "m",
        {
            "0002_second.py": _STEP,
            "0001_first.sql": "SELECT 1;",
            "__init__.py": "",
            "helper.py": "raise RuntimeError('not a migration')",
        },
    )
    scripts = discover_migrations(root)
    assert [(s.version, s.name, s.filename) for s in scripts] == [
        (1, "first", "0001_first.sql"),
        (2, "second", "0002_second.py"),
    ]
    assert scripts[1].checksum == _checksum(_STEP)
    assert scripts[1].sql == _STEP


def test_discover_rejects_one_version_in_both_forms(tmp_path: Path) -> None:
    root = _write_chain(tmp_path / "m", {"0001_a.sql": "SELECT 1;", "0001_b.py": _STEP})
    with pytest.raises(MigrationDiscoveryError, match="duplicate migration version 1"):
        discover_migrations(root)


def test_discover_missing_directory_raises(tmp_path: Path) -> None:
    with pytest.raises(MigrationDiscoveryError, match="not found"):
        discover_migrations(tmp_path / "absent")


# --------------------------------------------------------------------------- #
# Apply                                                                        #
# --------------------------------------------------------------------------- #
async def test_apply_fresh_replays_whole_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();", "0002_second.sql": "CREATE TABLE b();"})

    applied = await apply_migrations([MigrationEntry("skeleton", root, settings)])

    assert [(a.version, a.name) for a in applied] == [(1, "first"), (2, "second")]
    db = cluster.db_for(settings)
    assert db.history_table_created is True
    assert [(row[0], row[1]) for row in db.history] == [("skeleton", 1), ("skeleton", 2)]
    assert db.applied_ddl == ["CREATE TABLE a();", "CREATE TABLE b();"]
    assert db.lock.locked() is False


async def test_apply_runs_only_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    body_1 = "CREATE TABLE a();"
    root = _write_chain(tmp_path / "m", {"0001_first.sql": body_1, "0002_second.sql": "CREATE TABLE b();"})
    _seed(cluster.db_for(settings), "skeleton", 1, "first", _checksum(body_1))

    applied = await apply_migrations([MigrationEntry("skeleton", root, settings)])

    assert [a.version for a in applied] == [2]
    assert cluster.db_for(settings).applied_ddl == ["CREATE TABLE b();"]


async def test_apply_up_to_date_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    body = "CREATE TABLE a();"
    root = _write_chain(tmp_path / "m", {"0001_first.sql": body})
    _seed(cluster.db_for(settings), "skeleton", 1, "first", _checksum(body))

    applied = await apply_migrations([MigrationEntry("skeleton", root, settings)])

    assert applied == []


async def test_apply_checksum_mismatch_is_hard_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})
    _seed(cluster.db_for(settings), "skeleton", 1, "first", "deadbeef")

    with pytest.raises(ChecksumMismatchError, match="rewritten"):
        await apply_migrations([MigrationEntry("skeleton", root, settings)])
    # A mismatch aborts before any file runs, and the lock is still released.
    assert cluster.db_for(settings).applied_ddl == []
    assert cluster.db_for(settings).lock.locked() is False


async def test_apply_recorded_version_missing_from_files_is_hard_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})
    _seed(cluster.db_for(settings), "skeleton", 5, "gone", "abc123")

    with pytest.raises(ChecksumMismatchError) as refused:
        await apply_migrations([MigrationEntry("skeleton", root, settings)])
    assert str(refused.value) == (
        "component 'skeleton' version 5 ('gone') is applied but absent from this version; "
        "the database is ahead of the code"
    )


async def test_apply_out_of_order_pending_below_max_is_hard_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    body_1 = "CREATE TABLE a();"
    body_2 = "CREATE TABLE b();"
    body_3 = "CREATE TABLE c();"
    root = _write_chain(
        tmp_path / "m",
        {"0001_first.sql": body_1, "0002_second.sql": body_2, "0003_third.sql": body_3},
    )
    # 0001 and 0003 are applied; a back-inserted 0002 is now pending BELOW the max
    # applied version 3 — applying it would run out of order.
    db = cluster.db_for(settings)
    _seed(db, "skeleton", 1, "first", _checksum(body_1))
    _seed(db, "skeleton", 3, "third", _checksum(body_3))

    with pytest.raises(MigrationError, match="out-of-order"):
        await apply_migrations([MigrationEntry("skeleton", root, settings)])
    # Nothing ran and the lock is released — the refusal is loud, before any DDL.
    assert db.applied_ddl == []
    assert db.lock.locked() is False


async def test_apply_per_file_transaction_rolls_back_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_ok.sql": "CREATE TABLE a();", "0002_boom.sql": _BOOM})

    with pytest.raises(RuntimeError, match="migration DDL failed"):
        await apply_migrations([MigrationEntry("skeleton", root, settings)])

    db = cluster.db_for(settings)
    # 0001 committed; 0002's file failed so its history row rolled back with it.
    assert [row[1] for row in db.history] == [1]
    assert db.lock.locked() is False


async def test_apply_names_the_component_and_the_file_a_database_error_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_ok.sql": "CREATE TABLE a();", "0002_denied.sql": _DENIED})

    with pytest.raises(MigrationError) as refused:
        await apply_migrations([MigrationEntry("acme-notes", root, settings)])

    assert str(refused.value) == (
        "component 'acme-notes' migration 0002_denied.sql failed: permission denied for schema public"
    )
    assert isinstance(refused.value.__cause__, InsufficientPrivilege)
    db = cluster.db_for(settings)
    assert [row[1] for row in db.history] == [1]
    assert db.lock.locked() is False


async def test_a_python_file_is_applied_recorded_and_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(
        tmp_path / "m",
        {"0001_first.sql": "CREATE TABLE a();", "0002_second.py": _STEP, "0003_third.sql": "CREATE TABLE c();"},
    )
    entry = MigrationEntry("skeleton", root, settings)
    modules = set(sys.modules)

    before = await migration_status([entry])
    applied = await apply_migrations([entry])
    after = await migration_status([entry])

    assert [s.filename for s in before[0].pending] == ["0001_first.sql", "0002_second.py", "0003_third.sql"]
    assert [(a.version, a.name) for a in applied] == [(1, "first"), (2, "second"), (3, "third")]
    db = cluster.db_for(settings)
    assert db.applied_ddl == ["CREATE TABLE a();", "CREATE TABLE b();", "CREATE TABLE c();"]
    assert db.history[1] == ("skeleton", 2, "second", _checksum(_STEP))
    assert after[0].applied_versions == (1, 2, 3)
    assert after[0].is_up_to_date is True
    assert set(sys.modules) == modules


async def test_status_runs_no_code_of_a_python_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeCluster().install(monkeypatch)
    root = _write_chain(tmp_path / "m", {"0001_first.py": "raise RuntimeError('loaded')"})

    status = await migration_status([MigrationEntry("skeleton", root, _settings())])

    assert [s.filename for s in status[0].pending] == ["0001_first.py"]


async def test_a_python_file_with_postponed_annotations_declares_a_dataclass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    step = """\
from __future__ import annotations

from dataclasses import dataclass
from typing import get_type_hints


@dataclass
class Table:
    name: str


async def run(conn) -> None:
    assert get_type_hints(Table) == {"name": str}
    await conn.execute(f"CREATE TABLE {Table('b').name}();")
"""
    root = _write_chain(tmp_path / "m", {"0001_first.py": step})

    await apply_migrations([MigrationEntry("skeleton", root, settings)])

    assert cluster.db_for(settings).applied_ddl == ["CREATE TABLE b();"]


async def test_a_python_file_postpones_its_annotations_only_where_it_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    step = """\
async def run(conn, size: int = 0) -> None:
    assert run.__annotations__["size"] is int
    await conn.execute("CREATE TABLE b();")
"""
    root = _write_chain(tmp_path / "m", {"0001_first.py": step})

    await apply_migrations([MigrationEntry("skeleton", root, settings)])

    assert cluster.db_for(settings).applied_ddl == ["CREATE TABLE b();"]


@pytest.mark.parametrize(
    ("step", "cause", "text"),
    [
        (_STEP + "    raise ValueError('no such name')\n", ValueError, "ValueError: no such name"),
        (_STEP + "    import psycopg\n    raise psycopg.Rollback\n", psycopg.Rollback, "Rollback"),
        (_STEP + "    raise TimeoutError\n", TimeoutError, "TimeoutError"),
        (_STEP + "    {}['target_name']\n", KeyError, "KeyError: 'target_name'"),
        (f"async def run(conn) -> None:\n    await conn.execute({_DENIED!r})\n", InsufficientPrivilege, "denied"),
        ("async def run(conn) -> None\n", SyntaxError, "expected ':'"),
        ("import tai42_absent\n", ModuleNotFoundError, "tai42_absent"),
        ("from . import helper\n", ImportError, "no known parent package"),
        ("async def convert(conn) -> None: ...\n", AttributeError, "'run'"),
        ("def run(conn) -> None: ...\n", TypeError, "await"),
    ],
)
async def test_a_python_file_that_raises_leaves_no_row_stops_the_chain_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, cause: type[Exception], text: str
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(
        tmp_path / "m", {"0001_ok.sql": "CREATE TABLE a();", "0002_bad.py": step, "0003_later.sql": "CREATE TABLE c();"}
    )
    modules = set(sys.modules)

    with pytest.raises(MigrationError) as refused:
        await apply_migrations([MigrationEntry("acme-notes", root, settings)])

    told = str(refused.value)
    assert told.startswith(f"component 'acme-notes' migration 0002_bad.py failed: {cause.__name__}")
    assert text in told
    assert type(refused.value.__cause__) is cause
    db = cluster.db_for(settings)
    assert [row[1] for row in db.history] == [1]
    assert db.applied_ddl == ["CREATE TABLE a();"]
    assert db.lock.locked() is False
    assert set(sys.modules) == modules


async def test_the_row_factory_a_python_file_sets_reaches_no_other_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    step = "from psycopg.rows import dict_row\n\n\nasync def run(conn) -> None:\n    conn.row_factory = dict_row\n"
    first = _write_chain(tmp_path / "first", {"0001_step.py": step})
    second = _write_chain(
        tmp_path / "second", {"0001_old.sql": "CREATE TABLE a();", "0002_new.sql": "CREATE TABLE b();"}
    )
    db = cluster.db_for(settings)
    _seed(db, "acme-notes", 1, "old", _checksum("CREATE TABLE a();"))

    await apply_migrations(
        [MigrationEntry("skeleton", first, settings), MigrationEntry("acme-notes", second, settings)]
    )

    assert db.applied_ddl == ["CREATE TABLE b();"]


async def test_an_edited_python_member_is_no_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.py": _STEP})
    db = cluster.db_for(settings)
    _seed(db, "skeleton", 1, "first", _checksum("the text it was applied with"))
    entry = MigrationEntry("skeleton", root, settings)

    status = await migration_status([entry])
    applied = await apply_migrations([entry])

    assert status[0].is_up_to_date is True
    assert applied == []
    assert db.applied_ddl == []


async def test_a_second_runner_waits_for_the_lock_past_the_statement_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings(statement_timeout=_SHORT_TIMEOUT)
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})
    lock = cluster.db_for(settings).lock
    await lock.acquire()

    waiting = asyncio.create_task(apply_migrations([MigrationEntry("skeleton", root, settings)]))
    await asyncio.sleep(_SLOW_SECONDS)
    lock.release()

    assert [applied.version for applied in await waiting] == [1]


async def test_a_migration_file_runs_past_the_statement_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    root = _write_chain(tmp_path / "m", {"0001_slow.sql": _SLOW})

    applied = await apply_migrations([MigrationEntry("skeleton", root, _settings(statement_timeout=_SHORT_TIMEOUT))])

    assert [item.version for item in applied] == [1]


# --------------------------------------------------------------------------- #
# A failed connect                                                             #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("run", [apply_migrations, migration_status])
@pytest.mark.parametrize("error_type", [psycopg.OperationalError, PoolTimeout])
async def test_a_failed_connect_keeps_its_class_and_names_its_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run, error_type: type[psycopg.OperationalError]
) -> None:
    for name, db in (("DEFAULT", "main"), ("NOTESDB", "notes")):
        monkeypatch.setenv(f"TAI_DATABASE_{name}_PG_HOST", f"{db}-host")
        monkeypatch.setenv(f"TAI_DATABASE_{name}_PG_DB", db)
        monkeypatch.setenv(f"TAI_DATABASE_{name}_PG_PASSWORD", "s3cr3t")
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    cluster.refused_db, cluster.refusal = "notes", error_type("connection refused")
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})

    with pytest.raises(psycopg.OperationalError) as refused:
        await run(
            [
                MigrationEntry("skeleton", root, database_settings("default")),
                MigrationEntry("acme-notes", root, database_settings("notesdb")),
            ]
        )

    assert type(refused.value) is error_type
    assert str(refused.value) == (
        "could not connect to Postgres database 'notesdb' at notes-host:5432/notes: connection refused"
    )


async def test_an_error_on_an_open_connection_is_not_told_as_a_failed_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})

    async def lost(conn: object, component: str) -> dict:
        raise psycopg.OperationalError("the connection is closed")

    monkeypatch.setattr(migrations, "_read_history", lost)

    with pytest.raises(psycopg.OperationalError) as raised:
        await migration_status([MigrationEntry("skeleton", root, _settings())])
    assert str(raised.value) == "the connection is closed"


# --------------------------------------------------------------------------- #
# Advisory lock + multi-DSN                                                    #
# --------------------------------------------------------------------------- #
async def test_advisory_lock_serialises_concurrent_runners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();", "0002_second.sql": "CREATE TABLE b();"})
    entry = MigrationEntry("skeleton", root, settings)

    first, second = await asyncio.gather(apply_migrations([entry]), apply_migrations([entry]))

    # Exactly one runner applied the chain; the other waited on the lock, then read
    # the now-full history and applied nothing. History has no duplicate rows.
    assert sorted([len(first), len(second)]) == [0, 2]
    db = cluster.db_for(settings)
    assert [row[1] for row in db.history] == [1, 2]


async def test_multi_dsn_gets_separate_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    skeleton_settings = _settings(db="core")
    plugin_settings = _settings(db="plugin_db")
    skeleton_root = _write_chain(tmp_path / "sk", {"0001_base.sql": "CREATE TABLE a();"})
    plugin_root = _write_chain(tmp_path / "pl", {"0001_base.sql": "CREATE TABLE b();"})

    applied = await apply_migrations(
        [
            MigrationEntry("skeleton", skeleton_root, skeleton_settings),
            MigrationEntry("accounts-postgres", plugin_root, plugin_settings),
        ]
    )

    assert {a.component for a in applied} == {"skeleton", "accounts-postgres"}
    assert [row[0] for row in cluster.db_for(skeleton_settings).history] == ["skeleton"]
    assert [row[0] for row in cluster.db_for(plugin_settings).history] == ["accounts-postgres"]
    # Distinct DSNs are distinct databases.
    assert cluster.db_for(skeleton_settings) is not cluster.db_for(plugin_settings)


async def test_same_dsn_components_share_one_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    skeleton_root = _write_chain(tmp_path / "sk", {"0001_base.sql": "CREATE TABLE a();"})
    plugin_root = _write_chain(tmp_path / "pl", {"0001_base.sql": "CREATE TABLE b();"})

    await apply_migrations(
        [
            MigrationEntry("skeleton", skeleton_root, settings),
            MigrationEntry("accounts-postgres", plugin_root, settings),
        ]
    )

    # One database, one history table, both components recorded.
    assert len(cluster.dbs) == 1
    assert {row[0] for row in cluster.db_for(settings).history} == {"skeleton", "accounts-postgres"}


# --------------------------------------------------------------------------- #
# Status                                                                       #
# --------------------------------------------------------------------------- #
async def test_status_reports_pending_and_up_to_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();", "0002_second.sql": "CREATE TABLE b();"})
    entry = MigrationEntry("skeleton", root, settings)

    before = await migration_status([entry])
    assert before[0].applied_versions == ()
    assert [s.version for s in before[0].pending] == [1, 2]
    assert before[0].is_up_to_date is False

    await apply_migrations([entry])

    after = await migration_status([entry])
    assert after[0].applied_versions == (1, 2)
    assert after[0].pending == ()
    assert after[0].is_up_to_date is True


async def test_status_reports_mismatch_without_raising(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})
    _seed(cluster.db_for(settings), "skeleton", 1, "first", "deadbeef")

    status = await migration_status([MigrationEntry("skeleton", root, settings)])

    assert status[0].is_up_to_date is False
    assert [m.version for m in status[0].mismatches] == [1]
    assert status[0].mismatches[0].recorded_checksum == "deadbeef"
    assert status[0].mismatches[0].current_checksum == _checksum("CREATE TABLE a();")


async def test_status_never_creates_history_table_when_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A never-migrated DB: no history table. ``migration_status`` is READ-ONLY — it
    # issues no CREATE/GRANT (which a lesser-privileged boot-gate role could not run)
    # and reports every component fully pending.
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();", "0002_second.sql": "CREATE TABLE b();"})
    db = cluster.db_for(settings)
    assert db.history_table_created is False

    status = await migration_status([MigrationEntry("skeleton", root, settings)])

    # No DDL of any kind ran: the table was never created and nothing was executed
    # (a GRANT would have landed in ``applied_ddl``), so a role that cannot
    # CREATE/GRANT verifies chain state without crashing.
    assert db.history_table_created is False
    assert db.applied_ddl == []
    # Every migration reports pending, so a boot gate refuses correctly.
    assert status[0].applied_versions == ()
    assert [s.version for s in status[0].pending] == [1, 2]
    assert status[0].is_up_to_date is False


async def test_status_same_component_distinct_dsn_not_collapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The skeleton boot gate passes several entries all with component="skeleton",
    # each carrying a DIFFERENT feature DSN. Statuses must map one-per-entry so a
    # stale DSN is never masked by an up-to-date sibling with the same component.
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    up_to_date = _settings(db="applied_db")
    pending = _settings(db="pending_db")
    body = "CREATE TABLE a();"
    root = _write_chain(tmp_path / "m", {"0001_first.sql": body})
    # One DSN is fully migrated; the other has never run.
    _seed(cluster.db_for(up_to_date), "skeleton", 1, "first", _checksum(body))

    statuses = await migration_status(
        [
            MigrationEntry("skeleton", root, up_to_date),
            MigrationEntry("skeleton", root, pending),
        ]
    )

    # Two distinct statuses in input order — the pending one is not overwritten.
    assert len(statuses) == 2
    assert statuses[0].is_up_to_date is True
    assert statuses[1].is_up_to_date is False
    assert [s.version for s in statuses[1].pending] == [1]
    # A boot-gate-style "any not up_to_date" check refuses on the stale second DSN.
    assert any(not status.is_up_to_date for status in statuses)


# --------------------------------------------------------------------------- #
# History table DDL                                                            #
# --------------------------------------------------------------------------- #
async def test_unlock_failure_is_logged_not_masked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})
    cluster.db_for(settings).fail_unlock = True

    with caplog.at_level("WARNING", logger="tai42_kit.db.migrations"):
        applied = await apply_migrations([MigrationEntry("skeleton", root, settings)])

    # The run's outcome survives — the unlock failure is logged, never raised over it.
    assert [a.version for a in applied] == [1]
    assert "advisory unlock failed" in caplog.text


# --------------------------------------------------------------------------- #
# Pinned connection wiring                                                     #
# --------------------------------------------------------------------------- #
async def test_apply_migrations_opens_one_pinned_connection_per_dsn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The runner opens its per-DSN connection through the kit's pinned seam, so the
    # whole run holds one dedicated connection for the session-scoped advisory lock.
    seen: list[PostgresConnectionSettings] = []

    @asynccontextmanager
    async def fake_pinned(settings: PostgresConnectionSettings):
        seen.append(settings)
        yield _FakeConnection(_FakeDb())

    monkeypatch.setattr(migrations, "pinned_connection", fake_pinned)

    root = _write_chain(tmp_path / "comp", {"0001_a.sql": "CREATE TABLE t (x int);"})
    await apply_migrations([MigrationEntry("comp", root, _settings())])
    # One DSN group -> one pinned connection.
    assert len(seen) == 1


def test_history_ddl_defines_table_and_grants_public() -> None:
    ddl = " ".join(migrations._HISTORY_DDL.split())
    assert "CREATE TABLE IF NOT EXISTS tai_schema_history" in ddl
    for column in ("component text", "version integer", "name text", "checksum text", "applied_at timestamptz"):
        assert column in ddl
    assert "PRIMARY KEY (component, version)" in ddl
    assert "GRANT SELECT ON tai_schema_history TO PUBLIC" in ddl


# --------------------------------------------------------------------------- #
# assert_chain_applied — the shared boot-gate primitive                        #
# --------------------------------------------------------------------------- #
async def test_assert_chain_applied_clean_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    body = "CREATE TABLE a();"
    root = _write_chain(tmp_path / "m", {"0001_first.sql": body})
    _seed(cluster.db_for(settings), "skeleton", 1, "first", _checksum(body))

    result = await assert_chain_applied([MigrationEntry("skeleton", root, settings)], remediation="Run the fix.")
    assert result is None


async def test_assert_chain_applied_pending_raises_with_remediation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})

    with pytest.raises(SchemaOutOfDateError) as excinfo:
        await assert_chain_applied([MigrationEntry("skeleton", root, settings)], remediation="Do XYZ then restart.")
    message = str(excinfo.value)
    # The stale detail names the component and its pending file, and the caller's
    # remediation is appended verbatim — kit hard-codes no CLI verb of its own.
    assert "skeleton: 1 pending (0001_first.sql)" in message
    assert message.endswith("Do XYZ then restart.")
    assert "database schema is out of date — refusing to start" in message


async def test_assert_chain_applied_mismatch_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    root = _write_chain(tmp_path / "m", {"0001_first.sql": "CREATE TABLE a();"})
    _seed(cluster.db_for(settings), "skeleton", 1, "first", "deadbeef")

    with pytest.raises(SchemaOutOfDateError) as refused:
        await assert_chain_applied([MigrationEntry("skeleton", root, settings)], remediation="fix it")
    assert str(refused.value) == (
        "database schema is out of date — refusing to start: skeleton: checksum mismatch on version(s) 1. fix it"
    )


async def test_assert_chain_applied_tells_a_database_ahead_of_the_code_from_a_changed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _FakeCluster()
    cluster.install(monkeypatch)
    settings = _settings()
    body = "CREATE TABLE a();"
    root = _write_chain(tmp_path / "m", {"0001_first.sql": body})
    db = cluster.db_for(settings)
    _seed(db, "skeleton", 1, "first", _checksum(body))
    _seed(db, "skeleton", 2, "later", "abc123")

    with pytest.raises(SchemaOutOfDateError) as refused:
        await assert_chain_applied([MigrationEntry("skeleton", root, settings)], remediation="fix it")
    assert str(refused.value) == (
        "database schema is out of date — refusing to start: skeleton: version(s) 2 applied but absent from this "
        "version, so the database is ahead of the code. fix it"
    )
