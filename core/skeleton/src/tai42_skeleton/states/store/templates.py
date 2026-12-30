"""The ``state_templates`` table — template document reads, the version probe, upsert, and delete.

Every write to a template row draws its ``version`` from the ``state_catalog_versions`` sequence in the
statement that changes it, so a version never repeats for a name, even across a delete and a re-create.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final, LiteralString
from uuid import uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb
from tai42_contract.states.ownership import StateTemplateOwnership

from .base import _StoreBase
from .configuration_write import library_changed

_TEMPLATE_COLUMNS: Final[LiteralString] = (
    "name, id, body, programs, jq_source, ownership, shipped_hash, updated_at, version"
)


def _template(row: dict[str, Any]) -> dict[str, Any]:
    """The template ``row`` as its readers take it, its ``ownership`` a :class:`StateTemplateOwnership`."""
    return {**row, "ownership": StateTemplateOwnership.model_validate(row["ownership"])}


class _TemplateStore(_StoreBase):
    """The ``state_templates`` table."""

    async def get_template(self, name: str) -> dict[str, Any] | None:
        async with self._read_cursor(None) as cur:
            await cur.execute(
                f"SELECT {_TEMPLATE_COLUMNS} FROM state_templates WHERE name = %s",  # noqa: S608 constant column list, no input
                (name,),
            )
            row = await cur.fetchone()
            return None if row is None else _template(row)

    async def list_templates(self) -> list[dict[str, Any]]:
        async with self._read_cursor(None) as cur:
            await cur.execute(f"SELECT {_TEMPLATE_COLUMNS} FROM state_templates ORDER BY name")  # noqa: S608 constant column list, no input
            return [_template(row) for row in await cur.fetchall()]

    async def list_template_ownership(self) -> list[tuple[str, StateTemplateOwnership]]:
        """Every template's name and its ownership, in name order."""
        async with self._read_cursor(None) as cur:
            await cur.execute("SELECT name, ownership FROM state_templates ORDER BY name")
            return [
                (row["name"], StateTemplateOwnership.model_validate(row["ownership"])) for row in await cur.fetchall()
            ]

    async def write_template_ownership(self, name: str, ownership: StateTemplateOwnership) -> bool:
        """Store ``name``'s ownership and stamp every declaration it is attached on; ``False`` when none is stored."""
        async with self.attached_template_write([name]) as conn, conn.cursor() as cur:
            await cur.execute(
                "UPDATE state_templates SET ownership = %s, version = nextval('state_catalog_versions') "
                "WHERE name = %s",
                (Jsonb(ownership.model_dump(mode="json")), name),
            )
            return cur.rowcount > 0

    async def remove_templates(self, names: Collection[str]) -> None:
        """Delete each template of ``names`` that stands, attached or not, and stamp every declaration it was on.

        The attachments stay, under a name no template stands under.
        """
        async with self.attached_template_write(names) as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM state_templates WHERE name = ANY(%s)", (sorted(set(names)),))

    @asynccontextmanager
    async def attached_template_write(
        self, names: Collection[str], *, declarations: Collection[str] = ()
    ) -> AsyncIterator[AsyncConnection[Any]]:
        """One transaction whose body writes the rows of the templates ``names``, attached or not.

        The declarations they are attached on are locked before the body, as a replace locks them, with those of
        ``declarations``, which the body writes too; the former are stamped a new version after it. The commit
        evicts the jq library.
        """
        templates = sorted(set(names))
        async with self.begin() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT DISTINCT state FROM state_attachments WHERE template = ANY(%s)", (templates,))
                states = [row["state"] for row in await cur.fetchall()]
            await self.lock_declarations([*states, *declarations], conn=conn)
            yield conn
            await self.restamp_attached(templates, conn=conn)
            library_changed()

    async def template_version(self, name: str) -> int | None:
        """The template row's ``version``, or ``None`` when no template ``name`` is stored — the catalog probe."""
        async with self._read_cursor(None) as cur:
            await cur.execute("SELECT version FROM state_templates WHERE name = %s", (name,))
            row = await cur.fetchone()
            return None if row is None else int(row["version"])

    async def template_ids(self, names: Collection[str], *, conn: AsyncConnection[Any]) -> dict[str, str]:
        """The ``id`` of each template of ``names`` that stands, by name, as the transaction of ``conn`` sees them."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT name, id FROM state_templates WHERE name = ANY(%s)", (sorted(set(names)),))
            return {row["name"]: row["id"] for row in await cur.fetchall()}

    async def attached_template_states(self) -> dict[str, list[str]]:
        """The states each template record is attached on, in no order, keyed by the record's ``id``.

        One aggregate over the attachments table for the whole catalog. A record with no
        attach is absent from the map.
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT template_id, array_agg(state) AS states FROM state_attachments GROUP BY template_id"
            )
            return {row["template_id"]: row["states"] for row in await cur.fetchall()}

    async def upsert_template(
        self,
        name: str,
        body: dict[str, Any],
        shipped_hash: str | None,
        *,
        programs: Mapping[str, str],
        jq_source: str | None,
        ownership: StateTemplateOwnership,
        conn: AsyncConnection[Any] | None = None,
    ) -> int:
        """Write a template document with its rendered program texts; its new ``version``.

        ``programs`` is the rendered jq of each of the document's ``template_jq`` programs, by name, and
        ``jq_source`` its jq file's text as typed, ``None`` where it has none. ``ownership`` is the one the
        row holds after the write, a create's and an existing row's alike. An existing row keeps its
        ``id``, a new one draws it.
        ``shipped_hash`` is the seed applier's canonical-body hash on a shipped default (NULL
        for an operator upload); it is the only field the applier uses to tell an unedited
        shipped template from an operator-owned one. With ``conn`` the write joins the caller's
        transaction (a template replace bumps every attached declaration in the same one). The commit evicts the
        jq library where the template has a jq file.
        """
        async with self._write_cursor(conn) as cur:
            await cur.execute(
                "INSERT INTO state_templates "
                "(name, id, body, programs, jq_source, ownership, shipped_hash, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (name) DO UPDATE SET body = EXCLUDED.body, programs = EXCLUDED.programs, "
                "jq_source = EXCLUDED.jq_source, ownership = EXCLUDED.ownership, "
                "shipped_hash = EXCLUDED.shipped_hash, updated_at = now(), "
                "version = nextval('state_catalog_versions') RETURNING version",
                (
                    name,
                    uuid4().hex,
                    Json(body),
                    Json(dict(programs)),
                    jq_source,
                    Jsonb(ownership.model_dump(mode="json")),
                    shipped_hash,
                ),
            )
            version = int((await cur.fetchone())["version"])
            if jq_source is not None:
                # The template's jq file is the library's only while this row stands.
                library_changed()
            return version
