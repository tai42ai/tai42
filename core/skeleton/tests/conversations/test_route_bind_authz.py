"""Route create/edit binds the ``runs_as`` through the shared bind gate:
pass-role plus the token-free-evaluable condition scan.

The gate runs for real against a faked policy store (only acting-caller resolution is
stubbed); a refusal must write NO row.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, OWNER_USER_ID_CLAIM
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.access_control import role_grants as role_grants_module
from tai42_skeleton.app.conversations_facet import ConversationsFacet
from tai42_skeleton.authz.execution import RunsAsWriteError
from tai42_skeleton.conversations.target_validators import TargetBindValidatorRegistry
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError

from .._fakes.access_control_gate import set_access_control
from .._fakes.live_principals import every_owner_live
from .._fakes.template_renderer import FakeTemplateRenderer
from ..access_control.conftest import (
    FakeAccessControlPg,
    FakeRedis,
    install_access_control_stores,
)
from .conftest import RoutingRowsManager, _EchoInput


class _RelayAgent(MemorylessTestAgent):
    """A plain, non-asking agent — the bind gate reads its ``tool_names`` (none), so it binds freely."""

    tool_name = "relay"
    ToolInput = _EchoInput

    async def run(self, *, user_message=None, **kwargs):
        return ""


class _FakeAgents:
    def all_agents(self):
        return {"relay": _RelayAgent()}


class _FakeApp:
    def __init__(self) -> None:
        self.agents = _FakeAgents()
        self.storage = SimpleNamespace(provider=None)
        self._target_validator_registry = TargetBindValidatorRegistry()
        self.conversations = ConversationsFacet(self)  # pyright: ignore[reportArgumentType]

    def target_validator(self, target_kind, target_name):
        return self._target_validator_registry.get(target_kind, target_name)


class _FakeStorage:
    resource_manager = FakeTemplateRenderer()


class _FakeCondApp:
    """Bound onto ``tai42_app`` so the token-free scan can render a policy condition."""

    storage = _FakeStorage()


@pytest.fixture
def env(monkeypatch):
    """A faked policy store carrying the keys under test, the dict routing manager, and a
    fake agent registry — the real bind gate reads the store, only the acting caller is
    set per test. Access control is on: the bind gate decides only then."""
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    redis = FakeRedis()
    # alice: a non-admin caller (a real scope, no owner claim, not ``"*"``).
    pg.add_policy("alice", scopes=["conversations"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-alice"})
    # root: the admin discriminator — a condition-free ``"*"`` policy that is not owned.
    pg.add_policy("root", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-root"})
    # A key alice owns, token-free-evaluable — the bindable one.
    pg.add_policy(
        "k-owned",
        scopes=["conversations"],
        policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-owned"},
    )
    # carol owns ``k-other`` and carries real authority, so the only refusal on that key
    # is pass-role.
    pg.add_policy("carol", scopes=["conversations"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-carol"})
    # A key owned by someone else — alice may not delegate it.
    pg.add_policy(
        "k-other",
        scopes=["conversations"],
        policy_data={OWNER_USER_ID_CLAIM: "carol", KEY_FINGERPRINT_CLAIM: "fp-k-other"},
    )
    # A key alice owns whose jq condition a tokenless fire cannot evaluate.
    pg.add_policy(
        "k-cond",
        scopes=["conversations"],
        policy_data={OWNER_USER_ID_CLAIM: "alice", KEY_FINGERPRINT_CLAIM: "fp-k-cond"},
        condition={"content": '.identity.department == "eng"'},
    )
    install_access_control_stores(monkeypatch, pg, redis)
    role_grants_module.reset_role_grants_cache()

    manager = RoutingRowsManager()
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: manager)
    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance, "_app", _FakeApp())

    from tai42_contract.app import tai42_app

    with tai42_app.bound(_FakeCondApp()):
        yield manager


def _as_caller(monkeypatch, user_id: str) -> None:
    """Make ``user_id``'s account the identity the authority seam reads as bound."""
    from tai42_skeleton.operations import _authority

    from .._fakes.caller_identity import caller_identity

    monkeypatch.setattr(_authority, "get_execution_identity", lambda: caller_identity(user_id))
    monkeypatch.setattr(
        "tai42_skeleton.authz.execution_identity.get_execution_identity", lambda: caller_identity(user_id)
    )

    every_owner_live(monkeypatch)


async def _create(runs_as: str) -> dict:
    return await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as=runs_as,
        callback_url="https://cb.example/x",
    )


# -- pass-role: may this caller delegate this key? ----------------------------


async def test_binds_a_key_the_caller_owns(env, monkeypatch):
    _as_caller(monkeypatch, "alice")
    result = await _create("k-owned")
    assert result["created"] is True
    assert "chat" in env.rows


async def test_rejects_a_key_the_caller_does_not_own(env, monkeypatch):
    _as_caller(monkeypatch, "alice")
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await _create("k-other")
    # A refused bind leaves NO row behind.
    assert "chat" not in env.rows


async def test_an_admin_s_route_runs_as_a_key_of_its_own_never_another_s(env, monkeypatch):
    _as_caller(monkeypatch, "root")
    with pytest.raises(RunsAsWriteError, match=r"^runs_as names a key the owner does not hold$"):
        await _create("k-other")
    assert "chat" not in env.rows


# -- the token-free-evaluable condition scan ----------------------------------


async def test_rejects_a_token_dependent_condition_key(env, monkeypatch):
    _as_caller(monkeypatch, "alice")
    # alice OWNS k-cond, so pass-role clears and the refusal is the condition scan —
    # carrying its raw diagnostic, which she may read.
    with pytest.raises(BadRequestError, match="condition reads an identity claim beyond"):
        await _create("k-cond")
    assert "chat" not in env.rows
