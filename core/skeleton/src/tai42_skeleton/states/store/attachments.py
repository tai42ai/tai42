"""The ``state_attachments`` table — its reads and its row writes.

An attachment write changes its state's effective schema, so each runs as the row write of a guarded schema change
(:mod:`tai42_skeleton.states.store.schema_change`), which holds the declaration's lock and stamps the new schema. Its
transaction's commit evicts the jq library (:mod:`tai42_skeleton.states.store.configuration_write`).
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any, Final

from psycopg import AsyncConnection, sql
from psycopg.types.json import Json, Jsonb
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership

from tai42_skeleton.db.lock_keys import STATE_ATTACHMENTS_LOCK_NAMESPACE
from tai42_skeleton.db.locks import advisory_name_lock
from tai42_skeleton.states.db import STATES_COMPONENT

from .base import _StoreBase
from .configuration_write import library_changed

_ATTACHMENT_COLUMNS: Final = sql.SQL("state, template, template_id, path, parameters, declarations, updated_at")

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
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT {columns} FROM state_attachments WHERE state = %s AND template = %s").format(
                    columns=_ATTACHMENT_COLUMNS
                ),
                (state, template),
            )
            return await cur.fetchone()

    async def list_attachments_for_state(self, state: str) -> list[dict[str, Any]]:
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT {columns} FROM state_attachments WHERE state = %s ORDER BY template").format(
                    columns=_ATTACHMENT_COLUMNS
                ),
                (state,),
            )
            return list(await cur.fetchall())

    async def list_attachments_to_record(self, template_id: str) -> list[dict[str, Any]]:
        """The attachments made to the template record ``template_id``."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT {columns} FROM state_attachments WHERE template_id = %s ORDER BY state").format(
                    columns=_ATTACHMENT_COLUMNS
                ),
                (template_id,),
            )
            return list(await cur.fetchall())

    async def list_attachments_of_template(self, template: str) -> list[dict[str, Any]]:
        """The attachments that name ``template``, whichever record under that name each was made to."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT {columns} FROM state_attachments WHERE template = %s ORDER BY state").format(
                    columns=_ATTACHMENT_COLUMNS
                ),
                (template,),
            )
            return list(await cur.fetchall())

    async def list_states_attaching(self, templates: list[str]) -> list[tuple[str, str]]:
        """``(template, state)`` of every attachment made to the record of one of ``templates``, in that order."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT t.name AS template, m.state FROM state_attachments m JOIN state_templates t "
                "ON t.id = m.template_id WHERE t.name = ANY(%s) ORDER BY t.name, m.state",
                (templates,),
            )
            return [(row["template"], row["state"]) for row in await cur.fetchall()]

    async def list_all_attachments(self) -> list[dict[str, Any]]:
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT {columns} FROM state_attachments ORDER BY state, template").format(
                    columns=_ATTACHMENT_COLUMNS
                )
            )
            return list(await cur.fetchall())

    async def list_attached_programs(self) -> list[dict[str, Any]]:
        """Every attachment whose template stands, with what its functions are made of and whose they are.

        The template's stored ``body`` and rendered program texts, and the ownership of the state
        (``state_ownership``) and of the template (``template_ownership``).
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT m.state, m.template, m.path, m.parameters, m.declarations, "
                "mo.body, mo.programs, d.ownership AS state_ownership, "
                "mo.ownership AS template_ownership "
                "FROM state_attachments m JOIN state_templates mo ON mo.name = m.template "
                "JOIN state_declarations d ON d.name = m.state "
                "ORDER BY m.state, m.template"
            )
            return [
                {
                    **row,
                    "state_ownership": StateOwnership.model_validate(row["state_ownership"]),
                    "template_ownership": StateTemplateOwnership.model_validate(row["template_ownership"]),
                }
                for row in await cur.fetchall()
            ]

    async def upsert_attachment(
        self,
        state: str,
        template: str,
        path: list[str],
        parameters: dict[str, Any],
        declarations: dict[str, Any],
        *,
        template_id: str,
        conn: AsyncConnection[Any] | None = None,
    ) -> None:
        """Write an attachment row, made to the template record ``template_id``.

        The template's row is locked first, so a write of that row either sees this attachment and stamps its state
        a new version, or is read by it.
        """
        async with self._write_cursor(conn) as cur:
            await cur.execute("SELECT name FROM state_templates WHERE name = %s FOR SHARE", (template,))
            await cur.execute(
                "INSERT INTO state_attachments "
                "(state, template, template_id, path, parameters, declarations, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (state, template) DO UPDATE SET template_id = EXCLUDED.template_id, path = EXCLUDED.path, "
                "parameters = EXCLUDED.parameters, declarations = EXCLUDED.declarations, updated_at = now()",
                (state, template, template_id, Jsonb(path), Json(parameters), Json(declarations)),
            )
            library_changed()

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
            library_changed()

    async def delete_attachment(self, state: str, template: str, *, conn: AsyncConnection[Any] | None = None) -> None:
        """Delete an attachment row; :class:`StateNotFoundError` when there is no such attachment.

        A consumer's bindings are DERIVED (never stored), so the delete cleans up nothing else.
        """
        async with self._write_cursor(conn) as cur:
            await cur.execute("DELETE FROM state_attachments WHERE state = %s AND template = %s", (state, template))
            _refuse_unattached(cur, state, template)
            library_changed()


def _refuse_unattached(cur: Any, state: str, template: str) -> None:
    """Refuse a write of one attachment row that matched none."""
    if cur.rowcount == 0:
        raise StateNotFoundError(f"template {template!r} is not attached on state {state!r}")
