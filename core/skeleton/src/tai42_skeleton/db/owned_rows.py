"""What the stores of owned records share: the pool of their rows, the ownership column and an owner's removal."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import sql
from tai42_contract.ownership import OwnedRecord
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient
from tai42_kit.db import component_store_configured, component_store_settings

from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.not_configured import not_configured_message
from tai42_skeleton.operations.errors import NotSupportedError


def require_owned_rows(store: str) -> None:
    """Refuse, naming ``store`` and the setting, where no skeleton database is configured."""
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(not_configured_message(store))


def owned_rows_pool(store: str) -> Any:
    """The skeleton database's pool; with none configured, the refusal that names ``store``."""
    require_owned_rows(store)
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


def ownership_column(record: OwnedRecord) -> Json:
    """The ownership fields of ``record``, as its row's ``ownership`` column holds them."""
    return Json(record.model_dump(mode="json", include=set(OwnedRecord.model_fields)))


async def remove_owned_rows(store: str, table: str, owner: str, names: Sequence[str]) -> list[str]:
    """Delete each of ``names`` of ``table`` that is ``owner``'s; returns the names no row stands under after it.

    With no database configured no row stands.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        return list(names)
    rows = sql.Identifier(table)
    async with owned_rows_pool(store) as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            sql.SQL("DELETE FROM {} WHERE name = ANY(%s) AND ownership->>'owner' = %s").format(rows),
            (list(names), owner),
        )
        await cur.execute(sql.SQL("SELECT name FROM {} WHERE name = ANY(%s)").format(rows), (list(names),))
        standing = {name for (name,) in await cur.fetchall()}
    return [name for name in names if name not in standing]


__all__ = ["owned_rows_pool", "ownership_column", "remove_owned_rows", "require_owned_rows"]
