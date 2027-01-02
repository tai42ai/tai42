"""A rendered template kept for its next use holds no stored file longer than its reader may use the file."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import OwnedKindRegistration, OwnerRewrite, RecordDisabledError
from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.states.models import StateTemplateDocument

from tai42_skeleton.app import instance
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.store import PostgresStatesStore
from tai42_skeleton.storage.kind_registration import stored_file_registration

from .._fakes.bus import FakeBus
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.states_gate import set_states_service_gate
from .conftest import FakeStatesPg

_CHECK = "checks/limit.jq"

_TEMPLATE = {
    "kind": "state-template",
    "name": "probe",
    "schema": {"type": "object", "properties": {"n": {}}},
    "regimes": [{"path": ["n"], "regime": "free"}],
    "declarations": {"schema": {"type": "object"}, "check": {"id": _CHECK}},
}


async def _disabled(files: OwnedKindRegistration, record: Any) -> None:
    await files.write_enabled(_CHECK, record, False)


async def _moved(files: OwnedKindRegistration, record: Any) -> None:
    moved = OwnerRewrite(name=_CHECK, owner="bob", transferred_by="bob", transferred_at=datetime.now(UTC))
    await files.rewrite_owner(moved, record)


@pytest.mark.parametrize(
    ("act", "refusal"), [(_disabled, RecordDisabledError), (_moved, TemplateValidationError)], ids=["disable", "move"]
)
async def test_an_act_on_a_file_that_ends_its_reader_s_use_ends_the_render_that_read_it(
    states_pg: FakeStatesPg,
    monkeypatch: pytest.MonkeyPatch,
    act: Callable[[OwnedKindRegistration, Any], Awaitable[None]],
    refusal: type[Exception],
) -> None:
    records = stage_gated_stored_files(monkeypatch)
    stage_stored_file(records, _CHECK, "true", owner="alice")
    bus = FakeBus()
    monkeypatch.setattr(instance.app, "_bus", bus)
    set_states_service_gate(monkeypatch, configured=True)
    svc = StatesService(store=PostgresStatesStore())
    with tai42_app.bound(instance.app), bound_caller_identity("alice"):
        await svc.put_template(StateTemplateDocument.model_validate(_TEMPLATE), replace=False)
        assert "true" in str(await svc.get_rendered_template("probe"))

        await act(stored_file_registration(), records.records[_CHECK])
        assert [op for op, _targets, _local in bus.publish_calls] == [{"op": "evict_template", "path": _CHECK}]

        with pytest.raises(refusal):
            await svc.get_rendered_template("probe")
