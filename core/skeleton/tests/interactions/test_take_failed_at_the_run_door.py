"""A take of a failed run's waiting outcome at the run-tool door answers the failure the run stored."""

from __future__ import annotations

import pytest
from tai42_contract.states import StateSubject
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import tools as tools_ops
from tai42_skeleton.operations.errors import OperationFailedError

from .._fakes.mcp_surface import clean_server
from .._interactions_store import configure_interactions_store
from ._continuation_support import visit_candidates, visit_state_context

pytestmark = pytest.mark.usefixtures(clean_server.__name__)

_TAKE_TOOL = {
    "title": "interactions",
    "module": "tai42_skeleton.tools.builtin.interactions",
    "include": ["resume_parked"],
}


async def test_a_failed_take_answers_the_stored_failure_whole(monkeypatch, fake_redis, fake_client_ctx):
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    monkeypatch.setattr(visit_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)
    failure = {"status": "failed", "reason": "the upstream refused the call"}
    await InteractionStore(settings.key_prefix).add_outcome(
        fake_redis,
        completion_id="cid",
        interaction_id="i1",
        status="failed",
        result=failure,
        candidates=visit_candidates(),
        retention_ttl=3600,
    )
    subject = StateSubject(target_kind="agent", target_name="a", kind="person", key="pA")

    async with instance.app.app_context(Manifest.model_validate({"tools": [_TAKE_TOOL]})):
        with state_context(visit_state_context()), pytest.raises(OperationFailedError) as answered:
            await tools_ops.run_tool("resume_parked", {"interaction_id": "cid"}, subject)

    assert answered.value.extra == {"outcome": failure}
