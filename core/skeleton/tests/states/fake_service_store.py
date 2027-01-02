"""Shared in-memory fakes for the states-service unit tests.

An in-memory stand-in for :class:`PostgresStatesStore` covering the methods the service
drives, plus the declaration/subject/template helpers and the fake resource manager the
by-id save/attach paths render through — enough to pin the service's validate+apply logic
without a live Postgres.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.models import StateDeclaration, StateSubject, StateTemplateDocument, WriteOrigin
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
from tai42_kit.states.apply import apply_ops as apply_path_ops
from tai42_kit.states.apply import partition_guarded
from tai42_kit.states.record_validation import validate_document

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.declarations import DeclarationScalars
from tai42_skeleton.states.store.held_saves import HeldUnderLock
from tai42_skeleton.states.store.restore import RestoreOutcome
from tai42_skeleton.states.store.schema_change import ChangedDeclaration
from tai42_skeleton.states.store.store import PostgresStatesStore
from tai42_skeleton.states.store.trace import _refuse_composing_shape, _traced_paths, stamp_trace, trace_stamp
from tai42_skeleton.states.store.writes import DerivedOps

from .._fakes.template_renderer import FakeTemplateRenderer
from .owned_rows import STATE_OWNERSHIP, TEMPLATE_OWNERSHIP
from .stored_programs import stored_programs

_ORIGIN = WriteOrigin(consumer="c")

# The stored resources a by-id declarations ``check`` names, keyed by id → its jq body,
# plus the by-id state/template ``schema`` bodies (rendered text is parsed as JSON).
_CHECK_RESOURCES = {
    "capped-check": 'if .count <= $parameters.limit then true else "count exceeds the attach limit" end',
    "stored-state-schema": '{"type": "object", "properties": {"n": {"type": "integer"}}}',
    "stored-fragment-schema": '{"type": "object", "properties": {"y": {"type": "integer"}}}',
    "not-json-schema": "this is not JSON",
}


def _record_of(attachment: dict[str, Any]) -> str:
    """The template record ``attachment`` was made to; one a test stores without it, the one of its name."""
    return attachment.get("template_id", attachment["template"])


class FakeStatesStore(PostgresStatesStore):
    """An in-memory stand-in for :class:`PostgresStatesStore` covering the methods the
    service drives — enough to pin the service's validate+apply logic. Every read returns a
    deep copy, as a database read is a snapshot a later write never changes in place. Its
    pending-save outbox is always empty: every drain finds nothing outstanding."""

    def __init__(self) -> None:
        self.declarations: dict[str, dict[str, Any]] = {}
        self.templates: dict[str, dict[str, Any]] = {}
        self.attachments: dict[tuple[str, str], dict[str, Any]] = {}
        self.records: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.write_rows: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
        self.applied_origins: list[Any] = []
        self.migrations: dict[str, list[dict[str, Any]]] = {}
        self.upsert_attach_calls = 0
        self.op_ledger_stale = 0
        self.prune_ops_days: int | None = None
        self.locked: list[list[str]] = []
        # The attachments lock is a real mutex, as the advisory lock is: a second acquire waits.
        # ``events`` records its holds and the attachment writes in the order they happen.
        self._attachments_mutex = asyncio.Lock()
        self.events: list[tuple[str, ...]] = []
        # ``state_catalog_versions``: every catalog row write takes the next value, so a version
        # never repeats for a name. A row a test stores directly carries no version and reads as 1,
        # below every value this hands out.
        self._catalog_version = 1

    def _next_version(self) -> int:
        self._catalog_version += 1
        return self._catalog_version

    def _bump(self, state: str) -> None:
        self.declarations[state]["version"] = self._next_version()

    def own_state(self, name: str, ownership: StateOwnership) -> None:
        self.declarations[name]["ownership"] = ownership
        self._bump(name)

    def own_template(self, name: str, ownership: StateTemplateOwnership) -> None:
        self.templates[name]["ownership"] = ownership
        self.templates[name]["version"] = self._next_version()
        for state, template in self.attachments:
            if template == name:
                self._bump(state)

    def _attachment_rows(self, state: str) -> list[dict[str, Any]]:
        return copy.deepcopy(
            [
                {
                    "template": m["template"],
                    "path": m["path"],
                    "parameters": m["parameters"],
                    "declarations": m["declarations"],
                    **self._attached_template(m["template"]),
                }
                for (s, _t), m in sorted(self.attachments.items())
                if s == state
            ]
        )

    def _attached_template(self, name: str) -> dict[str, Any]:
        row = self.templates.get(name)
        if row is None:
            return {"template_version": None, "template_ownership": None, "body": None, "programs": None}
        return {
            "template_version": row.get("version", 1),
            "template_ownership": row.get("ownership", TEMPLATE_OWNERSHIP),
            "body": row["body"],
            "programs": stored_programs(row),
        }

    async def declaration_version(self, name):
        row = self.declarations.get(name)
        return None if row is None else row.get("version", 1)

    async def declaration_versions(self, names):
        return {name: self.declarations[name].get("version", 1) for name in names if name in self.declarations}

    async def declaration_scalars(self, name, *, conn=None):
        row = self.declarations.get(name)
        if row is None:
            return None
        return DeclarationScalars(
            row.get("version", 1),
            list(row["subject_kinds"]),
            row["default_subject_kind"],
            row.get("ownership", STATE_OWNERSHIP),
        )

    async def read_state_entry_rows(self, cur, state):
        row = self.declarations[state]
        ownership = row.get("ownership", STATE_OWNERSHIP)
        return ownership, copy.deepcopy(row["effective_schema"]), self._attachment_rows(state)

    async def read_state_catalog_rows(self, state):
        row = self.declarations.get(state)
        if row is None:
            return None, []
        return {"version": 1, "ownership": STATE_OWNERSHIP, **copy.deepcopy(row)}, self._attachment_rows(state)

    async def lock_declarations(self, names, *, conn):
        self.locked.append(sorted(set(names)))

    async def template_version(self, name):
        row = self.templates.get(name)
        return None if row is None else row.get("version", 1)

    async def _entry(self, catalog, state):
        decl = self.declarations.get(state)
        if decl is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        return copy.deepcopy(decl), await catalog.write_entry(None, state, decl.get("version", 1))

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        """A transaction boundary: snapshot the tables on enter, restore them on any
        exception (a real rollback), so a reconcile + attach write commit or roll back as
        one — the atomicity the real store gives through a shared connection."""
        snapshot = (
            copy.deepcopy(self.records),
            copy.deepcopy(self.attachments),
            copy.deepcopy(self.declarations),
            copy.deepcopy(self.templates),
            copy.deepcopy(self.migrations),
            list(self.applied_origins),
        )
        try:
            yield object()
        except BaseException:
            (
                self.records,
                self.attachments,
                self.declarations,
                self.templates,
                self.migrations,
                self.applied_origins,
            ) = snapshot
            raise

    # declarations
    async def get_declaration(self, name):
        row = self.declarations.get(name)
        return None if row is None else {"ownership": STATE_OWNERSHIP, **copy.deepcopy(row)}

    async def list_declarations(self):
        return [{"ownership": STATE_OWNERSHIP, **row} for row in copy.deepcopy(list(self.declarations.values()))]

    async def list_declaration_ownership(self):
        return [(name, row.get("ownership", STATE_OWNERSHIP)) for name, row in sorted(self.declarations.items())]

    async def upsert_declaration_row(
        self,
        name,
        description,
        schema,
        subject_kinds,
        default_subject_kind,
        retention_days,
        *,
        effective_schema,
        ownership,
        conn,
    ):
        self.declarations[name] = {
            "name": name,
            "description": description,
            "schema": schema,
            "effective_schema": effective_schema,
            "subject_kinds": list(subject_kinds),
            "default_subject_kind": default_subject_kind,
            "retention_days": retention_days,
            "ownership": ownership,
            "updated_at": 1,
        }

    async def change_declaration_guarded(
        self, name, *, effective_schema, decide, write_row=None, held_saves=(), migration=None, conn=None
    ):
        async with self.begin() if conn is None else nullcontext(conn) as joined:
            existing = copy.deepcopy(self.declarations.get(name))
            per_kind: dict[str, int] = {}
            for state, _tk, _tn, sk, _key in self.records:
                if state == name:
                    per_kind[sk] = per_kind.get(sk, 0) + 1
            held = HeldUnderLock(saves=list(held_saves), records=[], uncounted=[])
            await decide(existing, per_kind, held, self.stream_state_records(joined, name))
            if write_row is not None:
                await write_row(joined)
            self.declarations[name]["effective_schema"] = effective_schema
            self._bump(name)
            version = self.declarations[name]["version"]
            migrated = None
            if migration is not None and existing is not None:
                migrated = 0
                async for row in self.stream_state_records(joined, name):
                    key = (name, row["target_kind"], row["target_name"], row["subject_kind"], row["subject_key"])
                    self.records[key] = await migration.migrate(row)
                    self.applied_origins.append(migration.origin)
                    migrated += 1
                self.migrations.setdefault(name, []).insert(
                    0,
                    {
                        "from_version": existing.get("version", 1),
                        "to_version": version,
                        "program": migration.program,
                        "records": migrated,
                        "applied_at": datetime.now(UTC),
                        "door": migration.origin.door,
                        "actor": migration.origin.actor,
                        "template": migration.template,
                        "path": migration.path,
                    },
                )
            return ChangedDeclaration(version=version, held=list(held_saves), migrated=migrated)

    async def list_migrations(self, state):
        return copy.deepcopy(self.migrations.get(state, []))

    async def stream_state_records(  # pyright: ignore[reportIncompatibleMethodOverride] - the base streams off the connection, this store off its own rows
        self, conn, state
    ):
        for (name, target_kind, target_name, kind, key), data in sorted(self.records.items(), key=lambda kv: kv[0]):
            if name == state:
                yield {
                    "target_kind": target_kind,
                    "target_name": target_name,
                    "subject_kind": kind,
                    "subject_key": key,
                    "data": copy.deepcopy(data),
                }

    async def delete_declaration(self, name):
        self.migrations.pop(name, None)
        return self.declarations.pop(name, None) is not None

    async def count_records(self, state):
        return sum(1 for stored, *_ in self.records if stored == state)

    async def field_stats(self, state):
        per_kind: dict[str, int] = {}
        for s, _tk, _tn, sk, _key in self.records:
            if s == state:
                per_kind[sk] = per_kind.get(sk, 0) + 1
        return sum(per_kind.values()), {}, per_kind

    # templates
    async def get_template(self, name):
        row = self.templates.get(name)
        return None if row is None else self._template_row(row)

    async def list_templates(self):
        return [self._template_row(row) for row in self.templates.values()]

    @staticmethod
    def _template_row(row):
        unset = {"id": row["name"], "jq_source": None, "ownership": TEMPLATE_OWNERSHIP}
        return {**unset, **copy.deepcopy(row), "programs": stored_programs(row)}

    async def list_template_ownership(self):
        return [(name, row.get("ownership", TEMPLATE_OWNERSHIP)) for name, row in sorted(self.templates.items())]

    @asynccontextmanager
    async def attached_template_write(self, names, *, declarations=()) -> AsyncIterator[Any]:
        states = {state for state, template in self.attachments if template in names}
        async with self.begin() as conn:
            await self.lock_declarations([*states, *declarations], conn=conn)
            yield conn
            await self.restamp_attached(names, conn=conn)

    async def restamp_attached(self, templates: Collection[str], *, conn):
        for state in {state for state, template in self.attachments if template in templates}:
            self._bump(state)

    async def template_ids(self, names, *, conn):
        return {name: self._template_row(self.templates[name])["id"] for name in names if name in self.templates}

    async def attached_template_states(self):
        held: dict[str, list[str]] = {}
        for (state, _template), row in sorted(self.attachments.items()):
            held.setdefault(_record_of(row), []).append(state)
        return held

    async def writes(self, state, subject, *, limit, before):
        rows = list(
            self.write_rows.get((state, subject.target_kind, subject.target_name, subject.kind, subject.key), [])
        )
        start = 0 if before is None else next((i for i, r in enumerate(rows) if r["id"] < before), len(rows))
        return copy.deepcopy(rows[start : start + limit])

    async def upsert_template(self, name, body, shipped_hash, *, programs, jq_source, ownership, conn=None):
        version = self._next_version()
        held = self.templates.get(name)
        kept = uuid4().hex if held is None else held.get("id", name)
        self.templates[name] = {
            "name": name,
            "id": kept,
            "body": body,
            "programs": dict(programs),
            "jq_source": jq_source,
            "ownership": ownership,
            "shipped_hash": shipped_hash,
            "updated_at": 1,
            "version": version,
        }
        return version

    async def remove_templates(self, names):
        async with self.attached_template_write(names):
            for name in names:
                self.templates.pop(name, None)

    # attachments
    async def list_attached_programs(self):
        return copy.deepcopy(
            [
                {
                    **{key: m[key] for key in ("state", "template", "path", "parameters", "declarations")},
                    "body": self.templates[m["template"]]["body"],
                    "programs": stored_programs(self.templates[m["template"]]),
                    "state_ownership": self.declarations[m["state"]].get("ownership", STATE_OWNERSHIP),
                    "template_ownership": self.templates[m["template"]].get("ownership", TEMPLATE_OWNERSHIP),
                }
                for _key, m in sorted(self.attachments.items())
                if m["template"] in self.templates
            ]
        )

    async def get_attachment(self, state, template):
        return copy.deepcopy(self.attachments.get((state, template)))

    async def list_attachments_for_state(self, state):
        return copy.deepcopy([v for (s, _m), v in self.attachments.items() if s == state])

    async def list_attachments_to_record(self, template_id):
        return copy.deepcopy([row for row in self.attachments.values() if _record_of(row) == template_id])

    async def list_attachments_of_template(self, template):
        return copy.deepcopy([v for (_s, m), v in self.attachments.items() if m == template])

    async def list_all_attachments(self):
        return copy.deepcopy(list(self.attachments.values()))

    @asynccontextmanager
    async def attachments_lock(self):
        async with self._attachments_mutex:
            self.events.append(("enter",))
            try:
                yield
            finally:
                self.events.append(("exit",))

    async def upsert_attachment(self, state, template, path, parameters, declarations, *, template_id, conn=None):
        self.upsert_attach_calls += 1
        self.events.append(("attach", state, template))
        self.attachments[(state, template)] = {
            "state": state,
            "template": template,
            "template_id": template_id,
            "path": path,
            "parameters": parameters,
            "declarations": declarations,
            "updated_at": 1,
        }

    async def update_attachment_declarations(self, state, template, declarations, *, conn=None):
        self.attachments[(state, template)]["declarations"] = declarations

    async def delete_attachment(self, state, template, *, conn=None):
        self.events.append(("detach", state, template))
        del self.attachments[(state, template)]

    # records
    async def read_record_view(self, state, subject, *, conn=None):
        row = self.records.get((state, subject.target_kind, subject.target_name, subject.kind, subject.key))
        return {
            "data": copy.deepcopy(row),
            "seq": None if row is None else 1.0,
            "canonical_subject": subject,
            "folded_from": [],
        }

    async def surviving_subjects(self, names, *, conn):
        return {name: name[1] for name in names}

    async def apply_ops(
        self,
        state,
        subject,
        ops,
        *,
        op_id,
        origin,
        catalog,
        validate_subject_in_txn,
        validate=True,
        conn=None,
        check_outbox=True,
    ):
        decl, entry = await self._entry(catalog, state)
        # The real store validates the subject inside the write txn from the locked declaration's
        # subject_kinds; mirror that so the service's admission refusals still fire end to end.
        await validate_subject_in_txn(list(decl["subject_kinds"]), subject)
        key = (state, subject.target_kind, subject.target_name, subject.kind, subject.key)
        current = self.records.get(key)
        if isinstance(ops, DerivedOps):
            ops = await ops.derive(copy.deepcopy(current))
        _refuse_composing_shape(ops, entry.regime_paths)
        self.applied_origins.append(origin)
        # Mirror the store's chokepoint so the service-level provenance test is end to
        # end: compose the state's traced paths from its attachments + templates and stamp
        # ``_trace`` from the COMPLETED origin (the stamping mechanics themselves are pinned
        # in test_store.py). A state with no traced attach leaves the ops untouched.
        attach_rows = [
            {"template": m["template"], "path": m["path"], "body": self.templates[m["template"]]["body"]}
            for (s, _template), m in self.attachments.items()
            if s == state and m["template"] in self.templates
        ]
        applied_ops, guarded_skipped = partition_guarded(current or {}, ops)
        if not applied_ops:
            return (True, current, None if current is None else 1.0, guarded_skipped)
        traced = _traced_paths(attach_rows)
        if traced:
            applied_ops = stamp_trace(applied_ops, traced, trace_stamp(origin))
        doc = apply_path_ops(current or {}, applied_ops)
        if validate:
            validate_document(entry.validator, doc)
        self.records[key] = doc
        return (True, doc, 1.0, guarded_skipped)

    async def restore_records(self, state, rows, *, origin, catalog, admit_persons_in_txn, overwrite):
        _decl, entry = await self._entry(catalog, state)
        self.applied_origins.append(origin)
        skipped = 0
        for row in rows:
            validate_document(entry.validator, row["data"])
            key = (state, row["target_kind"], row["target_name"], row["subject_kind"], row["subject_key"])
            if key in self.records and not overwrite:
                skipped += 1
                continue
            self.records[key] = row["data"]
        return RestoreOutcome(skipped=skipped, refused=[])

    async def restore_aliases(self, state, rows, *, admit_persons_in_txn, overwrite):
        self.restored_aliases = list(rows)
        return RestoreOutcome(skipped=0, refused=[])

    async def replace(
        self,
        state,
        subject,
        data,
        *,
        origin,
        catalog,
        validate_subject_in_txn,
        validate=True,
        conn=None,
        check_outbox=True,
    ):
        decl, entry = await self._entry(catalog, state)
        await validate_subject_in_txn(list(decl["subject_kinds"]), subject)
        if validate:
            validate_document(entry.validator, data)
        self.applied_origins.append(origin)
        self.records[(state, subject.target_kind, subject.target_name, subject.kind, subject.key)] = data
        return data, 1.0

    async def erase_subject(self, state, subject, *, origin):
        self.applied_origins.append(origin)
        self.records.pop((state, subject.target_kind, subject.target_name, subject.kind, subject.key), None)

    async def clear_subject(self, subject, *, origin):
        self.applied_origins.append(origin)
        victims = [
            key
            for key in self.records
            if key[1:] == (subject.target_kind, subject.target_name, subject.kind, subject.key)
        ]
        for key in victims:
            del self.records[key]
        return len(victims)

    async def fold_subject(self, state, subject, into, mode, *, origin, catalog, validate_subjects_in_txn):
        self.applied_origins.append(origin)
        return {
            "mode": mode,
            "from": {"kind": subject.kind, "key": subject.key},
            "into": {"kind": into.kind, "key": into.key},
            "already": False,
            "flattened": 0,
        }

    async def list_subjects(self, state, *, kind, limit, cursor, conn=None):
        rows = [
            {"target_kind": tk, "target_name": tn, "subject_kind": sk, "subject_key": key, "updated_at": 1.0}
            for (s, tk, tn, sk, key) in self.records
            if s == state and (kind is None or sk == kind)
        ]
        return rows[:limit]

    async def list_records(self, state, *, kind, limit, cursor, conn=None):
        rows = [
            {
                "target_kind": tk,
                "target_name": tn,
                "subject_kind": sk,
                "subject_key": key,
                "data": copy.deepcopy(data),
                "updated_at": 1.0,
            }
            for (s, tk, tn, sk, key), data in self.records.items()
            if s == state and (kind is None or sk == kind)
        ]
        return rows[:limit]

    async def search_records(self, state, containment, *, limit, cursor):
        rows = [
            {"target_kind": tk, "target_name": tn, "subject_kind": sk, "subject_key": key, "updated_at": 1.0}
            for (s, tk, tn, sk, key), data in self.records.items()
            if s == state and all(data.get(k) == v for k, v in containment.items())
        ]
        return rows[:limit]

    async def prune_expired(self, default_retention_days):
        return {"alerts": 2} if self.records else {}

    # the pending-save outbox: always empty
    async def outbox_unapplied_on_records(self, keys):
        return []

    async def outbox_unapplied_on_state(self, state):
        return []

    async def outbox_unapplied_states(self):
        return []

    async def outbox_outstanding_on_subjects(self, keys):
        return []

    async def outbox_check_records(self, conn, keys):
        return False

    async def prune_ops(self, retention_days):
        self.prune_ops_days = retention_days
        return self.op_ledger_stale


_STATE = StateDeclaration(
    name="alerts",
    schema={"type": "object", "properties": {"n": {"type": "integer"}}},
    subject_kinds=["thread"],
    default_subject_kind="thread",
)


def _subject(kind="thread", key="t1", tk: ConversationTargetKind = "agent", tn="a") -> StateSubject:
    return StateSubject(target_kind=tk, target_name=tn, kind=kind, key=key)


def _template_doc(name="tpl", **over) -> StateTemplateDocument:
    body = {
        "kind": "state-template",
        "name": name,
        "schema": {"type": "object", "properties": {"y": {"type": "integer"}}},
    }
    body.update(over)
    return StateTemplateDocument.model_validate(body)


class _FakeStorage:
    provider = None

    def __init__(self) -> None:
        self.resource_manager = FakeTemplateRenderer(_CHECK_RESOURCES)


class _FakeApp:
    def __init__(self) -> None:
        self.storage = _FakeStorage()


def fake_store_of(service: StatesService) -> FakeStatesStore:
    """The in-memory store ``service`` was built over."""
    store = service._store
    assert isinstance(store, FakeStatesStore)
    return store


def app_of(**parts: object) -> Any:
    """An app holding ``parts`` alone: what the code under test reads of one."""
    return SimpleNamespace(**parts)


def states_facet_over(service: StatesService) -> StatesFacet:
    """The states facet of an app whose states service is ``service``."""
    return StatesFacet(app_of(_states_service=service))


def binding_app(svc: Any) -> Any:
    """The app a state binding's render seam reaches: ``svc`` as its states, inline slots rendered to themselves."""
    return app_of(
        states=svc, storage=SimpleNamespace(resource_manager=FakeTemplateRenderer()), on_serving_loop=lambda: False
    )


def serve_only_the_known_person(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve a person store where only ``known`` resolves, to target ``agent/a``; every other id is unknown."""

    class _FakePersonStore:
        async def get_by_id(self, person_id: str, *, include_erasing: bool = False) -> object:
            if person_id == "known":
                return SimpleNamespace(person_id="known", target_kind="agent", target_name="a")
            return None

        async def is_erasing(self, person_id: str) -> bool:
            return False

    from tai42_skeleton.conversations import cache as cache_module
    from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
    from tai42_skeleton.conversations.settings import ConversationsSettings

    manager = RedisConversationsManager(ConversationsSettings())
    monkeypatch.setitem(vars(manager), "persons", _FakePersonStore())
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)


@contextmanager
def counted_begins(store: Any) -> Iterator[list[None]]:
    """Each transaction ``store`` opens inside the block appends one entry to the answered list; the
    block's end gives ``store`` its own ``begin`` back."""
    begins: list[None] = []
    original = store.begin

    def _counting_begin():
        begins.append(None)
        return original()

    store.begin = _counting_begin
    try:
        yield begins
    finally:
        store.begin = original
