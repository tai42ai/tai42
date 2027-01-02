"""A waiting save of a template's program, the template's schema a stored file private to its owner, on a REAL Postgres.

Its own task applies it with no account bound: the file is read with the right of the template's owner.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states import AttachBody, StateBatchWrite, StateTemplateDocument, WriteOrigin
from tai42_contract.states.ownership import StateOwnership

from tai42_skeleton.app import instance
from tai42_skeleton.app.build import build_app
from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.states.outbox.apply import apply_row
from tai42_skeleton.states.service.service import StatesService

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .conftest import OutboxBed, execute

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("door_context")]

_SCHEMA = {"type": "object", "properties": {"note": {"type": "string"}}}


@pytest.fixture
async def private(bed: OutboxBed, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[OutboxBed]:
    """The bed's state, owned by ``a``, with ``a``'s template attached at ``m``, its schema ``a``'s private file."""
    template = f"tp-{uuid.uuid4().hex[:12]}"
    program = {
        "purpose": "update",
        "params": ["note"],
        "writes": [["note"]],
        "jq": {"content": '[{op: "set", path: ["note"], value: $input.note}]'},
    }
    document = {"name": template, "schema": {"id": "a/schema"}, "template_jq": {"keep": program}}
    with tai42_app.bound(build_app()):
        stage_stored_file(stage_gated_stored_files(monkeypatch), "a/schema", json.dumps(_SCHEMA), owner="a")
        await bed.svc._store.write_declaration_ownership(bed.state, StateOwnership(owner="a"))
        with bound_caller_identity("a"):
            await bed.svc.put_template(StateTemplateDocument.model_validate(document), replace=False)
            await bed.svc.attach(bed.state, template, AttachBody(path=["m"]))
        yield bed
    await execute("DELETE FROM state_attachments WHERE state = %s", (bed.state,))
    await execute("DELETE FROM state_templates WHERE name = %s", (template,))


async def test_a_waiting_save_over_a_moved_record_runs_its_program_with_no_account_bound(private: OutboxBed) -> None:
    with bound_caller_identity("a"):
        await private.svc.replace(private.state, private.subject(), {"n": 1}, origin=WriteOrigin(consumer="c"))
        row = await private.enqueue(
            StateBatchWrite(
                state=private.state,
                subject=private.subject(),
                template_jq="keep",
                input={"note": "kept"},
                origin=WriteOrigin(consumer="c"),
            )
        )
    # The record moved since the save was staged, so its program runs again.
    await execute(
        "UPDATE state_records SET updated_at = updated_at + interval '1 second' WHERE state = %s", (private.state,)
    )
    # A process that holds nothing rendered yet.
    fresh = StatesService()
    instance.app.storage.resource_manager.clear_cache()

    await spawn_root_task(apply_row(fresh, row))

    assert await private.status(row) is None
    assert await execute("SELECT data FROM state_records WHERE state = %s", (private.state,)) == [
        ({"n": 1, "m": {"note": "kept"}},)
    ]
