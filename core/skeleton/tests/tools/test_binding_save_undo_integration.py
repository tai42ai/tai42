"""A REAL Postgres exercise of a binding save that does not complete on a state with a record: its attachment is
taken back in one transaction, or refused when a record holds a value at the attachment's path.

OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Without the opt-in the tests SKIP VISIBLY with a clear reason.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, LiteralString

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import SchemaNarrowsError
from tai42_contract.states.models import AttachBody, StateDeclaration, StateSubject, WriteOrigin
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import apply_migrations, component_store_settings
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.db import STATES_COMPONENT, states_entry
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.tools.binding_save import BindingSaveUndoError, saved_binding
from tai42_skeleton.tools.programs_attach_guard import preset_holder

from ..states.fake_service_store import _FakeApp
from ._binding_save_fixtures import Stored, binding, door_app
from ._binding_save_fixtures import template as make_template

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="k1")


class _WriteFailedError(RuntimeError):
    """The door's definition write failed after the region admitted its binding."""


async def _query(sql: LiteralString, params: tuple = ()) -> list[tuple[Any, ...]]:
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        return list(await (await conn.execute(sql, params)).fetchall())


@pytest.fixture
async def recorded(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[StatesService, str, str]]:
    """The service, a state with one record, and a stored template attached nowhere."""
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres binding-save undo test is opt-in: set {_OPT_IN_ENV}=1 and point the "
            "TAI_DATABASE_DEFAULT_PG_* env at a live Postgres to run it (one transaction, row locks — no fake)"
        )
    reset_all_settings()
    await apply_migrations([states_entry()])
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    Stored(monkeypatch, [])
    unique = uuid.uuid4().hex[:12]
    state, template = f"st_{unique}", f"tpl-{unique}"
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "additionalProperties": False}
    with tai42_app.bound(_FakeApp()):
        svc = StatesService()
        await svc.put_declaration(
            StateDeclaration(name=state, schema=schema, subject_kinds=["thread"], default_subject_kind="thread")
        )
        await svc.replace(state, _SUBJECT, {"text": "one"}, origin=WriteOrigin())
        await svc.put_template(make_template("free", name=template), replace=False)
        yield svc, state, template
        await svc.delete_declaration(state)
        await svc.delete_template(template)
    await release_loop_bound_resources()


async def _stored(state: str) -> list[list[tuple[Any, ...]]]:
    """The state's effective schema, its records, and how many ledger and history rows it has."""
    return [
        await _query("SELECT effective_schema FROM state_declarations WHERE name = %s", (state,)),
        await _query("SELECT subject_key, data, updated_at FROM state_records WHERE state = %s", (state,)),
        await _query("SELECT count(*) FROM state_writes WHERE state = %s", (state,)),
        await _query("SELECT count(*) FROM state_migrations WHERE state = %s", (state,)),
    ]


async def _failed_save(
    svc: StatesService, state: str, template: str, failure: _WriteFailedError, during: Callable[[], Awaitable[None]]
) -> None:
    """A door's save that attaches ``template`` on ``state``, runs ``during``, then fails its definition write."""
    async with saved_binding(door_app(svc), binding(state=state, templates=[template]), holder=preset_holder("p")):
        await during()
        raise failure


async def test_a_failed_definition_write_takes_the_attachment_back_and_leaves_the_record_as_it_was(
    recorded: tuple[StatesService, str, str],
) -> None:
    svc, state, template = recorded
    before = await _stored(state)
    failure = _WriteFailedError("the definition write failed")
    attached: list[str] = []

    async def _look() -> None:
        attached.extend(row["template"] for row in await svc.list_attachments(state))

    with pytest.raises(_WriteFailedError) as raised:
        await _failed_save(svc, state, template, failure, _look)
    assert raised.value is failure
    assert attached == [template]
    assert await svc.list_attachments(state) == []
    assert await _stored(state) == before


async def test_a_value_a_record_gained_at_the_path_keeps_the_attachment_and_is_logged(
    recorded: tuple[StatesService, str, str], caplog: pytest.LogCaptureFixture
) -> None:
    svc, state, template = recorded
    document = {"text": "one", template: {"rows": [{"id": 1}]}}
    failure = _WriteFailedError("the definition write failed")
    written: list[list[list[tuple[Any, ...]]]] = []

    async def _gain() -> None:
        await svc.replace(state, _SUBJECT, document, origin=WriteOrigin())
        written.append(await _stored(state))

    with pytest.raises(BindingSaveUndoError, match=f"template {template!r} on state {state!r}") as refused:
        await _failed_save(svc, state, template, failure, _gain)
    assert refused.value.__cause__ is failure
    assert "k1" not in str(refused.value)
    assert "agent/a thread/k1 holds a value at" in caplog.text
    assert await _stored(state) == written[0]
    assert len(await svc.list_attachments(state)) == 1
    record = await svc.read(state, _SUBJECT)
    assert record is not None
    assert record.data == document


async def test_a_detach_is_refused_over_a_record_that_holds_nothing_at_the_path(
    recorded: tuple[StatesService, str, str],
) -> None:
    svc, state, template = recorded
    await svc.attach(state, template, AttachBody(path=[template]))
    before = await _stored(state)
    with pytest.raises(SchemaNarrowsError, match="give a migration"):
        await svc.detach(state, template)
    assert await _stored(state) == before
    assert len(await svc.list_attachments(state)) == 1
