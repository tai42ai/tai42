"""The text of a statement as a fake database matches it."""

from __future__ import annotations

from psycopg import sql

Query = str | sql.Composable


def statement_text(query: Query) -> str:
    """``query``'s text, a composed statement rendered as the driver sends it."""
    return query if isinstance(query, str) else query.as_string()
