"""The direct doors' state context and the live-door scope they share.

The synchronous run-tool door, the background submit run, the MCP ``tools/call`` edge and the agent-run
SSE doors all deposit the same :class:`StateContext` under the door the request entered through, for a
named subject, with the acting principal of the identity the guard bound, so an async park indexes
under the caller's subject. Homed once here so the four doors cannot drift.
"""

from __future__ import annotations

from tai42_contract.states import StateSubject

from tai42_skeleton.states.api_context import api_state_context
from tai42_skeleton.states.context import current_state_context


def test_api_state_context_deposits_the_named_subject() -> None:
    subject = StateSubject(target_kind="tool", target_name="n", kind="thread", key="k")
    with api_state_context("api:tools", subject, actor="alice"):
        ctx = current_state_context()
        assert ctx is not None
        assert ctx.door == "api:tools"
        assert ctx.thread is None
        assert ctx.actor == "alice"
        assert ctx.candidates is not None
        assert ctx.candidates.target_kind == "tool"
        assert ctx.candidates.target_name == "n"
        assert dict(ctx.candidates.by_kind) == {"thread": "k"}
    assert current_state_context() is None


def test_api_state_context_without_a_subject_deposits_the_door_with_no_candidates() -> None:
    with api_state_context("mcp", None, actor="alice"):
        ctx = current_state_context()
        assert ctx is not None
        assert (ctx.door, ctx.candidates, ctx.thread, ctx.actor) == ("mcp", None, None, "alice")
    assert current_state_context() is None


def test_live_door_scope_attributes_the_key_and_deposits_the_principal() -> None:
    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import CallerIdentity
    from tai42_skeleton.states.api_context import live_door_scope
    from tai42_skeleton.tools.attribution import get_run_attribution

    identity = CallerIdentity(user_id="key-1", principal="alice", key_fingerprint="fp-1")
    subject = StateSubject(target_kind="tool", target_name="n", kind="thread", key="k")
    with execution_identity_scope(identity), live_door_scope("api:tools", subject, attribute=True):
        attribution = get_run_attribution()
        assert attribution is not None
        assert attribution.user_id == "key-1"
        ctx = current_state_context()
        assert ctx is not None
        assert (ctx.door, ctx.actor) == ("api:tools", "alice")
    assert get_run_attribution() is None
    assert current_state_context() is None


def test_live_door_scope_without_attribution_leaves_it_unset() -> None:
    from tai42_skeleton.authz.execution import execution_identity_scope
    from tai42_skeleton.authz.identity import CallerIdentity
    from tai42_skeleton.states.api_context import live_door_scope
    from tai42_skeleton.tools.attribution import get_run_attribution

    with live_door_scope("api:tools", None, attribute=True):
        assert get_run_attribution() is None
        ctx = current_state_context()
        assert ctx is not None
        assert ctx.actor is None
    identity = CallerIdentity(user_id="alice", principal="alice", key_fingerprint="")
    with execution_identity_scope(identity), live_door_scope("api:tools", None, attribute=False):
        assert get_run_attribution() is None


def test_unencodable_outcome_names_the_tool_and_path(caplog) -> None:
    import logging

    from tai42_skeleton.states.api_context import unencodable_outcome

    assert unencodable_outcome("probe", {"text": "fine"}) is None
    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.states.api_context"):
        refusal = unencodable_outcome("probe", {"text": "bad \ud800"})
    assert refusal is not None
    assert (refusal.tool_name, refusal.json_path) == ("probe", "$.text")
    assert any("cannot be JSON-encoded at $.text" in record.getMessage() for record in caplog.records)
