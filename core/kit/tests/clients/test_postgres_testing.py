"""The statement text a fake Postgres matches: a plain statement's own, a composed one's rendered."""

from __future__ import annotations

from psycopg import sql

from tai42_kit.clients.impl.postgres_testing import statement_text


def test_a_plain_statement_is_its_own_text() -> None:
    assert statement_text("SELECT name FROM things") == "SELECT name FROM things"


def test_a_composed_statement_is_rendered() -> None:
    query = sql.SQL("SELECT {column} FROM things").format(column=sql.Identifier("name"))
    assert statement_text(query) == 'SELECT "name" FROM things'
