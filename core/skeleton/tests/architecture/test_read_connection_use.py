"""A stand-alone Postgres read runs on ``read_connection``, never on a transactional connection.

``pool.connection()`` opens psycopg's implicit transaction, so a plain read pays a ``BEGIN`` and a
``COMMIT`` around its statements. Every function in the skeleton that opens ``pool.connection()``
must therefore open ``conn.transaction()``, or run a statement that is not a plain ``SELECT`` (a
write, a locking read), or be one of the named exceptions; and a function that opens
``skeleton_transaction()`` and holds statements must hold one that is not a plain ``SELECT``. A new
stand-alone read on either fails here, naming the function.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import tai42_skeleton

_SKELETON_SRC = Path(tai42_skeleton.__file__).parent

# Functions that open ``pool.connection()`` for a plain read on purpose.
_EXCEPTIONS = {
    # The liveness probes prove the ordinary connection path as it is.
    ("routers/health.py", "_ping_postgres"),
    ("cli/native/doctor_checks.py", "_probe_postgres"),
}

_SQL = re.compile(r"^\s*(SELECT|WITH|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|LOCK|MERGE|COPY|SET|DO)\b", re.I)
_NOT_A_PLAIN_SELECT = re.compile(
    r"\b(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|LOCK|MERGE|COPY|DO)\b"
    r"|\bFOR\s+(NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)\b|pg_advisory",
    re.I,
)


def _strings(node: ast.AST) -> list[str]:
    return [sub.value for sub in ast.walk(node) if isinstance(sub, ast.Constant) and isinstance(sub.value, str)]


def _names(node: ast.AST) -> set[str]:
    return {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name)}


def _constants(tree: ast.Module) -> dict[str, list[str]]:
    """The texts of each constant of the module: its own and those of the constants it is composed from."""
    values: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value
    texts: dict[str, list[str]] = {}
    for name in values:
        reached = {name}
        todo = [name]
        while todo:
            composed_from = (_names(values[todo.pop()]) & values.keys()) - reached
            reached |= composed_from
            todo += composed_from
        texts[name] = [text for part in values if part in reached for text in _strings(values[part])]
    return texts


def _opens_pool_connection(node: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Call)
        and isinstance(sub.func, ast.Attribute)
        and sub.func.attr == "connection"
        and isinstance(sub.func.value, ast.Name)
        and sub.func.value.id == "pool"
        for sub in ast.walk(node)
    )


def _opens_skeleton_transaction(node: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "skeleton_transaction"
        for sub in ast.walk(node)
    )


def _functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]


def _sql_of(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    constants: dict[str, list[str]],
    methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
) -> list[str]:
    """Every SQL text ``fn`` runs: its own literals, the module constants it names, the module methods it calls."""
    texts = _strings(fn)
    for name in _names(fn):
        texts += constants.get(name, [])
    for call in ast.walk(fn):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in methods:
            helper = methods[call.func.attr]
            if helper is not fn:
                texts += _strings(helper)
    return [text for text in texts if _SQL.match(text)]


def _standalone_reads_of(tree: ast.Module, relative: str) -> list[str]:
    offenders: list[str] = []
    constants = _constants(tree)
    functions = _functions(tree)
    methods = {fn.name: fn for fn in functions}
    for fn in functions:
        nested = [inner for inner in _functions(fn) if inner is not fn]
        if not _opens_pool_connection(fn) or any(_opens_pool_connection(inner) for inner in nested):
            continue
        if (relative, fn.name) in _EXCEPTIONS:
            continue
        opens_transaction = any(
            isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "transaction"
            for call in ast.walk(fn)
        )
        sql = _sql_of(fn, constants, methods)
        if opens_transaction or any(_NOT_A_PLAIN_SELECT.search(text) for text in sql):
            continue
        offenders.append(f"{relative}:{fn.lineno} {fn.name}")
    offenders += [
        f"{relative}:{fn.lineno} {fn.name}"
        for fn in functions
        if _opens_skeleton_transaction(fn)
        and (sql := _sql_of(fn, constants, methods))
        and not any(_NOT_A_PLAIN_SELECT.search(text) or text.startswith("SET ") for text in sql)
    ]
    return offenders


def _standalone_reads_in_a_transaction() -> list[str]:
    return [
        offender
        for path in sorted(_SKELETON_SRC.rglob("*.py"))
        for offender in _standalone_reads_of(
            ast.parse(path.read_text(encoding="utf-8")), path.relative_to(_SKELETON_SRC).as_posix()
        )
    ]


def test_every_standalone_read_runs_on_read_connection() -> None:
    offenders = _standalone_reads_in_a_transaction()
    assert offenders == [], "stand-alone reads in a transaction (use read_connection or skeleton_reading):\n" + (
        "\n".join(offenders)
    )


def test_the_scan_sees_a_standalone_read() -> None:
    tree = ast.parse(
        "async def read_one(pool):\n"
        "    async with pool.connection() as conn, conn.cursor() as cur:\n"
        "        await cur.execute('SELECT 1')\n"
    )
    (fn,) = _functions(tree)
    assert _opens_pool_connection(fn)
    assert _sql_of(fn, {}, {}) == ["SELECT 1"]


def test_the_scan_reads_a_statement_through_the_constants_it_is_composed_from() -> None:
    tree = ast.parse(
        "_COLUMNS = sql.SQL('name, body')\n"
        "_INSERT = sql.SQL('INSERT INTO things ({columns}) ').format(columns=_COLUMNS)\n"
        "_KEPT = sql.SQL('{insert}ON CONFLICT ').format(insert=_INSERT)\n"
        "_CREATE = sql.SQL('{kept}DO NOTHING').format(kept=_KEPT)\n"
        "_FROM = sql.SQL('SELECT {columns} FROM things').format(columns=_COLUMNS)\n"
        "_READ = sql.SQL('{chosen} WHERE name = %s').format(chosen=_FROM)\n"
        "async def create(pool):\n"
        "    async with pool.connection() as conn:\n"
        "        await conn.execute(_CREATE)\n"
        "async def read(pool):\n"
        "    async with pool.connection() as conn:\n"
        "        await conn.execute(_READ)\n"
    )
    assert _standalone_reads_of(tree, "things.py") == ["things.py:10 read"]


def test_the_scan_sees_a_standalone_read_in_a_skeleton_transaction() -> None:
    tree = ast.parse(
        "async def read():\n"
        "    async with skeleton_transaction() as conn:\n"
        "        await conn.execute('SELECT 1 FROM things')\n"
        "async def write():\n"
        "    async with skeleton_transaction() as conn:\n"
        "        await conn.execute('SELECT 1 FROM things')\n"
        "        await conn.execute('DELETE FROM things')\n"
        "async def handed_on():\n"
        "    async with skeleton_transaction() as conn:\n"
        "        await write_things_on(conn)\n"
    )
    assert _standalone_reads_of(tree, "things.py") == ["things.py:1 read"]
