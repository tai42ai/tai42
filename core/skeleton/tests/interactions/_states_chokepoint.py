"""The real states write chokepoint behind the process app, for a test reading a write's completed origin.

The process app's states service is swapped for a real :class:`StatesService` over the tests'
in-memory Postgres, and each enqueued pending save is held back from its apply, so a test reads
the origin the chokepoint completed onto every row a door binding's updates enqueued.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states import StateAttach, StateBinding, StateDeclaration, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.outbox import enqueue as enqueue_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore

from .._fakes.caller_identity import deployment_caller
from .._fakes.ownership_check import set_ownership_gate
from ..states.conftest import FakeStatesPg

_STATE = "probe-status"


def door_binding() -> StateBinding:
    """A door binding whose one update sets ``last`` from the terminal output's ``.ok``, on a thread subject."""
    return StateBinding(
        states=[
            StateAttach(
                state=_STATE,
                subject_expr=TemplatedText(
                    content='{target_kind: "agent", target_name: "a", kind: "thread", key: "t1"}'
                ),
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))],
            )
        ]
    )


async def serve_states_chokepoint(monkeypatch: pytest.MonkeyPatch, pg: FakeStatesPg) -> None:
    """Serve the process app's states through a real service over ``pg``, holding every save back."""
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    set_ownership_gate(monkeypatch, enable=False)
    service = StatesService(store=PostgresStatesStore())
    monkeypatch.setattr(instance.app._serving_core, "_states_service", service)  # pyright: ignore[reportPrivateUsage]

    async def _hold(_service: Any, _row_id: int, *, has_records: bool, has_calls: bool) -> None:
        return None

    monkeypatch.setattr(enqueue_mod, "dispatch_pending_save", _hold)
    with deployment_caller():
        await service.put_declaration(
            StateDeclaration(
                name=_STATE,
                schema={"type": "object", "properties": {"last": {"type": "integer"}}},
                subject_kinds=["thread"],
                default_subject_kind="thread",
            )
        )


def completed_origins(pg: FakeStatesPg) -> list[dict[str, Any]]:
    """The completed origin of every record write the held-back saves carry, in enqueue order."""
    return [record["completed_origin"] for _row_id, row in sorted(pg.outbox.items()) for record in row["records"]]
