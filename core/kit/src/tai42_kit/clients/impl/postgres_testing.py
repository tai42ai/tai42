"""The text of a statement as a fake Postgres matches it."""

from __future__ import annotations

from psycopg import sql

__all__ = ["Query", "statement_text"]

Query = str | sql.Composable


def statement_text(query: Query) -> str:
    """``query``'s text, a composed statement rendered with its placeholders as written."""
    return query if isinstance(query, str) else query.as_string()
