"""The ``state_attachments`` table — its reads and its row writes.

An attachment write changes its state's effective schema, so each runs as the row write of a guarded schema change
(:mod:`tai42_skeleton.states.store.schema_change`), which holds the declaration's lock and stamps the new schema. Its
transaction's commit evicts the jq library (:mod:`tai42_skeleton.states.store.configuration_write`).
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any, Final

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb
from tai42_contract.states.errors import StateNotFoundError
from tai42_kit.clients.impl.postgres import read_connection

from tai42_skeleton.db.lock_keys import STATE_ATTACHMENTS_LOCK_NAMESPACE
from tai42_skeleton.db.locks import advisory_name_lock
from tai42_skeleton.states.db import STATES_COMPONENT

from .base import _StoreBase
from .configuration_write import attachments_changed
from .connection import _pool, _settings

# The one name locked under ``STATE_ATTACHMENTS_LOCK_NAMESPACE``: the lock is fleet-wide, not per state.
_ATTACHMENTS_LOCK_NAME: Final = "state-attachments"


class _AttachmentStore(_StoreBase):
    """The ``state_attachments`` table."""

    def attachments_lock(self) -> AbstractAsyncContextManager[None]:
        """Hold the fleet-wide lock over the attachments and the door bindings judged against them.

        A transaction advisory lock on the states database, on a connection of its own; the acquire
        blocks, bounded by the DSN's ``statement_timeout``. Taking it twice from one task waits on
        itself: the service holds it re-entrantly.
        """
        return advisory_name_lock(STATES_COMPONENT, STATE_ATTACHMENTS_LOCK_NAMESPACE, _ATTACHMENTS_LOCK_NAME)

    async def get_attachment(self, state: str, template: str) -> dict[str, Any] | None:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT state, template, path, parameters, declarations, updated_at "
                "FROM state_attachments WHERE state = %s AND template = %s",
                (state, template),
            )
            return await cur.fetchone()

    async def list_attachments_for_state(self, state: str) -> list[dict[str, Any]]:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT state, template, path, parameters, declarations, updated_at "
                "FROM state_attachments WHERE state = %s ORDER BY template",
                (state,),
            )
            return list(await cur.fetchall())

    async def list_attachments_of_template(self, template: str) -> list[dict[str, Any]]:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT state, template, path, parameters, declarations, updated_at "
                "FROM state_attachments WHERE template = %s ORDER BY state",
                (template,),
            )
            return list(await cur.fetchall())

    async def list_all_attachments(self) -> list[dict[str, Any]]:
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT state, template, path, parameters, declarations, updated_at "
                "FROM state_attachments ORDER BY state, template"
            )
            return list(await cur.fetchall())

    async def list_attached_programs(self) -> list[dict[str, Any]]:
        """Every attachment with its template's stored ``template_jq`` section and rendered program texts."""
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT m.state, m.template, m.path, m.parameters, m.declarations, "
                "mo.body -> 'template_jq' AS template_jq, mo.programs "
                "FROM state_attachments m JOIN state_templates mo ON mo.name = m.template "
                "ORDER BY m.state, m.template"
            )
            return list(await cur.fetchall())

    async def upsert_attachment(
        self,
        state: str,
        template: str,
        path: list[str],
        parameters: dict[str, Any],
        declarations: dict[str, Any],
        *,
        conn: AsyncConnection[Any] | None = None,
    ) -> None:
        """Write an attachment row."""
        async with self._write_cursor(conn) as cur:
            await cur.execute(
                "INSERT INTO state_attachments (state, template, path, parameters, declarations, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (state, template) DO UPDATE SET path = EXCLUDED.path, "
                "parameters = EXCLUDED.parameters, declarations = EXCLUDED.declarations, updated_at = now()",
                (state, template, Jsonb(path), Json(parameters), Json(declarations)),
            )
            attachments_changed()

    async def update_attachment_declarations(
        self, state: str, template: str, declarations: dict[str, Any], *, conn: AsyncConnection[Any] | None = None
    ) -> None:
        """Rewrite an attachment's declarations; :class:`StateNotFoundError` when there is no such attachment."""
        async with self._write_cursor(conn) as cur:
            await cur.execute(
                "UPDATE state_attachments SET declarations = %s, updated_at = now() WHERE state = %s AND template = %s",
                (Json(declarations), state, template),
            )
            _refuse_unattached(cur, state, template)
            attachments_changed()

    async def update_attachment_parameters(
        self, state: str, template: str, parameters: dict[str, Any], *, conn: AsyncConnection[Any] | None = None
    ) -> None:
        """Rewrite an attachment's effective parameters; :class:`StateNotFoundError` when there is no such attachment.

        A template replace stores a newly defaulted parameter into a live attachment with it.
        """
        async with self._write_cursor(conn) as cur:
            await cur.execute(
                "UPDATE state_attachments SET parameters = %s, updated_at = now() WHERE state = %s AND template = %s",
                (Json(parameters), state, template),
            )
            _refuse_unattached(cur, state, template)
            attachments_changed()

    async def delete_attachment(self, state: str, template: str, *, conn: AsyncConnection[Any] | None = None) -> None:
        """Delete an attachment row; :class:`StateNotFoundError` when there is no such attachment.

        A consumer's bindings are DERIVED (never stored), so the delete cleans up nothing else.
        """
        async with self._write_cursor(conn) as cur:
            await cur.execute("DELETE FROM state_attachments WHERE state = %s AND template = %s", (state, template))
            _refuse_unattached(cur, state, template)
            attachments_changed()


def _refuse_unattached(cur: Any, state: str, template: str) -> None:
    """Refuse a write of one attachment row that matched none."""
    if cur.rowcount == 0:
        raise StateNotFoundError(f"template {template!r} is not attached on state {state!r}")
