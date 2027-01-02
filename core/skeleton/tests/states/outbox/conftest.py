"""Real-Postgres scaffolding for the pending-save outbox tests: the test bed.

The ``marks`` bed and its helpers hold writes on a conversation turn for its reply's outcome.

Like every real-Postgres states test it needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres; selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any, LiteralString

import pytest
from tai42_contract.conversations import ConversationTargetKind
from tai42_contract.doors import DoorDeclaration
from tai42_contract.states import AttachBody, StateTemplateDocument
from tai42_contract.states.models import (
    StateBatchWrite,
    StateContext,
    StateDeclaration,
    StateSubject,
    SubjectCandidates,
    WriteOrigin,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.states import db as states_db
from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.outbox import drain as drain_mod
from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.outbox import outcome as outcome_mod
from tai42_skeleton.states.outbox import sweep as sweep_mod
from tai42_skeleton.states.outbox.apply import run_calls
from tai42_skeleton.states.service.service import StatesService

from ..._env_gated_tiers import require_real_pg
from ..._fakes.caller_identity import deployment_caller
from ..._fakes.mcp_surface import remove_every_surface_tool
from ..._fakes.states_gate import set_states_service_gate
from ..._held_door import held_door
from ..._platform_chains import apply_platform_chains

SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}, "note": {"type": "string"}}}


async def execute(sql: LiteralString, params: tuple = ()) -> list[tuple[Any, ...]]:
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        cur = await conn.execute(sql, params)
        return list(await cur.fetchall()) if cur.description is not None else []


@dataclass
class OutboxBed:
    """A declared state on a real database, its service, and the saves held back from dispatch."""

    svc: StatesService
    state: str
    held: list[tuple[int, bool, bool]] = field(default_factory=list)

    def subject(
        self, key: str = "t1", *, target_kind: ConversationTargetKind = "agent", target_name: str = "a"
    ) -> StateSubject:
        return StateSubject(target_kind=target_kind, target_name=target_name, kind="thread", key=key)

    def write(self, subject: StateSubject, ops: list[dict[str, Any]], *, run_id: str | None = None) -> StateBatchWrite:
        return StateBatchWrite(
            state=self.state, subject=subject, ops=ops, origin=WriteOrigin(consumer="c", run_id=run_id)
        )

    async def enqueue(self, *writes: StateBatchWrite, calls: tuple[tuple[str, dict[str, Any]], ...] = ()) -> int:
        """Stage ``writes`` (one batch per write) and ``calls`` in a unit and commit it; the held-back row id.

        The unit commits inside a run named after the bed's state, so the row names that run and the
        teardown finds a calls-only row by it.
        """
        ambient = current_state_context() or StateContext(door="api:tools", candidates=None, thread=None)
        with state_context(ambient.model_copy(update={"run": self.state})):
            async with self.svc.open_unit() as unit:
                for write in writes:
                    await unit.stage([write])
                for target, arguments in calls:
                    await unit.defer_call(target, arguments)
                result = await unit.commit()
        if result.outbox_id is None:
            raise AssertionError("the unit enqueued nothing")
        return int(result.outbox_id)

    async def enqueue_together(self, *batches: list[StateBatchWrite]) -> list[int]:
        """One unit per batch, ALL staged before any commits (so none drains another), committed in order."""
        units = []
        async with AsyncExitStack() as stack:
            for batch in batches:
                unit = await stack.enter_async_context(self.svc.open_unit())
                await unit.stage(batch)
                units.append(unit)
            ids = [int((await unit.commit()).outbox_id or 0) for unit in units]
        return ids

    async def enqueue_refused(self, key: str = "t1") -> int:
        """A save its apply refuses: the state narrows while the write is still staged, then the unit commits."""
        async with self.svc.open_unit() as unit:
            await unit.stage([self.write(self.subject(key), [{"op": "set", "path": ["n"], "value": 1}])])
            with deployment_caller():
                await self.svc.put_declaration(
                    StateDeclaration(
                        name=self.state,
                        schema={"type": "object", "properties": {"n": {"type": "string"}}},
                        subject_kinds=["thread"],
                        default_subject_kind="thread",
                    )
                )
            result = await unit.commit()
        return int(result.outbox_id or 0)

    async def status(self, row_id: int) -> str | None:
        rows = await execute("SELECT status FROM state_outbox WHERE id = %s", (row_id,))
        return rows[0][0] if rows else None

    async def fail(self, row_id: int, *, error: str = "ValueValidationError: refused") -> None:
        await execute(
            "UPDATE state_outbox SET status = 'failed', failed_phase = 'records', failed_at = now(), last_error = %s "
            "WHERE id = %s",
            (error, row_id),
        )


def set_states_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    """Set ``STATES_*`` env values and reset the settings, as a config reload does, so the state store reads them."""
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    reset_all_settings()


@pytest.fixture
async def bed(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[OutboxBed]:
    require_real_pg("advisory locks, row locks and lock timeouts")
    reset_all_settings()
    await apply_platform_chains()
    set_states_service_gate(monkeypatch, configured=True)
    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    state = f"st_{uuid.uuid4().hex[:12]}"
    svc = StatesService()
    monkeypatch.setattr(drain_mod, "live_states_service", lambda: svc)
    monkeypatch.setattr(sweep_mod, "live_states_service", lambda: svc)
    monkeypatch.setattr(sweep_mod, "_stopping", False)
    test_bed = OutboxBed(svc=svc, state=state)

    async def _hold(service: Any, row_id: int, *, has_records: bool, has_calls: bool) -> None:
        test_bed.held.append((row_id, has_records, has_calls))

    monkeypatch.setattr(enqueue_mod, "dispatch_pending_save", _hold)
    with deployment_caller():
        await svc.put_declaration(
            StateDeclaration(name=state, schema=SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
        )
    yield test_bed
    await execute("DELETE FROM state_outbox WHERE states @> ARRAY[%s]::text[] OR run_id = %s", (state, state))
    await execute("DELETE FROM state_writes WHERE state = %s", (state,))
    await execute("DELETE FROM state_records WHERE state = %s", (state,))
    await execute("DELETE FROM state_declarations WHERE name = %s", (state,))


@pytest.fixture
async def surface(bed: OutboxBed) -> AsyncIterator[None]:
    """The app's server with no tool before and after."""
    await remove_every_surface_tool()
    yield
    await remove_every_surface_tool()


async def run_deferred(bed: OutboxBed, tool: str) -> int:
    """Defer one call to ``tool``, bound on the app's server, and run it; the save's id."""
    ctx = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"thread": "A"}),
        thread=None,
    )
    with state_context(ctx):
        row = await bed.enqueue(calls=((tool, {}),))
    await run_calls(bed.svc, row)
    return row


@pytest.fixture
async def marks(
    bed: OutboxBed, states_fake_app_bound: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[OutboxBed]:
    """The bed's state with a ``mark`` update program taking ``label`` and the outcome's ``status``.

    A template save compiles its programs through the bound app, so the fake app is bound first. The door
    :func:`on_turn` enters by is declared while the bed stands."""
    monkeypatch.setattr(outcome_mod, "live_states_service", lambda: bed.svc)
    template = f"tp-{uuid.uuid4().hex[:12]}"
    with deployment_caller():
        await bed.svc.put_template(
            StateTemplateDocument.model_validate(
                {
                    "name": template,
                    "schema": {"type": "object", "properties": {"n": {"type": "integer"}, "note": {"type": "string"}}},
                    "template_jq": {
                        "mark": {
                            "purpose": "update",
                            "params": ["label", "status"],
                            "writes": [["note"], ["n"]],
                            "jq": {
                                "content": '[{op: "set", path: ["note"], value: ($input.label + ":" + $input.status)},'
                                ' {op: "set", path: ["n"], value: ((.n // 0) + 1)}]'
                            },
                        },
                    },
                }
            ),
            replace=False,
        )
    await bed.svc.attach(bed.state, template, AttachBody(path=["m"]))
    with held_door(_TURN_DOOR):
        yield bed
    # A row holding calls only writes no state, so it is found by the turn context's thread instead.
    await execute(
        "DELETE FROM state_outbox WHERE states @> ARRAY[%s]::text[] OR subject_keys && ARRAY[%s]::text[]",
        (bed.state, _TURN_THREAD_KEY),
    )
    await execute("DELETE FROM state_attachments WHERE state = %s", (bed.state,))
    await execute("DELETE FROM state_templates WHERE name = %s", (template,))


_TURN_DOOR = DoorDeclaration(
    name="channel:twilio", identity="record", thread="session", may_start=("tool-run", "model-call"), owner=__name__
)
"""The door a held turn's message came in by."""

_TURN_THREAD_KEY = '["tool","relay","thread","t1"]'
"""The subject key of the thread :func:`on_turn`'s candidates name."""


def new_turn() -> str:
    """A fresh conversation turn id."""
    return f"turn-{uuid.uuid4().hex[:12]}"


@contextmanager
def on_turn(turn_id: str | None, *, door: str = _TURN_DOOR.name, run: str | None = None) -> Iterator[None]:
    """A state context on ``turn_id`` at ``door`` in run ``run``, its subject the thread ``t1`` of tool ``relay``."""
    ctx = StateContext(
        door=door,
        candidates=SubjectCandidates(target_kind="tool", target_name="relay", by_kind={}),
        thread="t1",
        turn_id=turn_id,
        run=run,
    )
    with state_context(ctx):
        yield


def mark_write(bed: OutboxBed, label: str = "asked", *, key: str = "t1", input_: Any = None) -> StateBatchWrite:
    """A write of the ``mark`` program on ``key``, by default with ``label`` as its only input."""
    return StateBatchWrite(
        state=bed.state,
        subject=bed.subject(key),
        template_jq="mark",
        input={"label": label} if input_ is None else input_,
        origin=WriteOrigin(consumer="c", run_id="run-1"),
    )


async def hold_on_outcome(bed: OutboxBed, turn_id: str, *writes: StateBatchWrite) -> None:
    """Commit a unit on ``turn_id`` holding ``writes`` for its reply's outcome."""
    with on_turn(turn_id):
        async with bed.svc.open_unit() as unit:
            await unit.stage([], on_outcome=list(writes))
            result = await unit.commit()
    assert result.outcome_writes == len(writes)
