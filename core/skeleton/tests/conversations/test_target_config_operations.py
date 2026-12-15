"""The per-target config operations: set (model-validate + target-exists + upsert),
get/list, delete, the key/placeholder refusals, and the backend-off 501."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.conversations import target_config as store_module
from tai42_skeleton.conversations.managers.in_memory_conversations_manager import InMemoryConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import target_reference as target_reference_module
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError
from tai42_skeleton.tools.programs_attach_guard import conversation_config_holder

from .._fakes.binding_save_seam import patch_saved_binding
from .._fakes.caller_identity import bound_caller_identity
from .fake_config_redis import FakeConfigRedis


class _FakeAgents:
    def __init__(self, names: set[str]) -> None:
        self._names = names

    def all_agents(self) -> dict[str, object]:
        return {name: object() for name in self._names}


class _FakeTools:
    def __init__(self, names: set[str]) -> None:
        self._names = names

    async def get_tool(self, key: str) -> object:
        from tai42_skeleton.tools.binding import UnknownToolError

        if key not in self._names:
            raise UnknownToolError(key)
        return object()

    async def get_tools(self) -> dict[str, object]:
        return {name: object() for name in self._names}

    async def has_tool(self, key: str) -> bool:
        return key in self._names


class _FakeApp:
    def __init__(self, agents: set[str], tools: set[str]) -> None:
        self.agents = _FakeAgents(agents)
        self.tools = _FakeTools(tools)
        self.storage = SimpleNamespace(provider=None)


@pytest.fixture
def wired(monkeypatch) -> FakeConfigRedis:
    """Backend ON, config store over a fake redis, an agent ``assistant`` and a tool
    ``lookup`` registered — the standard happy-path environment."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeConfigRedis()
    monkeypatch.setattr(store_module, "client_ctx", client_ctx_yielding(fake))
    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance, "_app", _FakeApp({"assistant"}, {"lookup"}))
    return fake


async def test_set_creates_then_upserts(wired):
    created = await ops.set_conversation_config("agent", "assistant")
    assert created["created"] is True
    assert created["config"] == {
        "target_kind": "agent",
        "target_name": "assistant",
        "multichannel": False,
        "greeting_template": None,
        "state_binding": None,
    }
    replaced = await ops.set_conversation_config(
        "agent", "assistant", multichannel=True, greeting_template="hi {pairing_code}"
    )
    assert replaced["created"] is False
    got = await ops.get_conversation_config("agent", "assistant")
    assert got["multichannel"] is True
    assert got["greeting_template"] == "hi {pairing_code}"


async def test_set_on_a_tool_target(wired):
    result = await ops.set_conversation_config("tool", "lookup", multichannel=True)
    assert result["created"] is True


async def test_list_returns_items_and_total(wired):
    await ops.set_conversation_config("agent", "assistant")
    await ops.set_conversation_config("tool", "lookup")
    listed = await ops.list_conversation_configs()
    assert listed["total"] == 2
    assert listed["unreadable"] == 0
    assert {(item["target_kind"], item["target_name"]) for item in listed["items"]} == {
        ("agent", "assistant"),
        ("tool", "lookup"),
    }


async def test_list_counts_an_indexed_member_with_no_row(wired):
    # A config member whose row is gone is skipped and COUNTED on the envelope, so the door
    # reports a shorter page as a truthful count and never a silent cut.
    await ops.set_conversation_config("agent", "assistant")
    wired.seed_member(
        ConversationsSettings().keyspace.target_config_names_key,
        "tool:ghost",
        ConversationsSettings().keyspace.target_config_version_key,
    )
    listed = await ops.list_conversation_configs()
    assert listed["total"] == 1
    assert listed["unreadable"] == 1


async def test_set_refuses_an_unknown_agent(wired):
    with pytest.raises(BadRequestError, match=r"^conversation config target agent 'ghost' is not a registered agent$"):
        await ops.set_conversation_config("agent", "ghost")


async def test_set_refuses_an_unknown_tool(wired):
    with pytest.raises(BadRequestError, match=r"^conversation config target tool 'ghost' is not a registered tool$"):
        await ops.set_conversation_config("tool", "ghost")


async def test_set_refuses_a_session_target_of_another_principal(wired, monkeypatch):
    async def read_record(session_id: str) -> SimpleNamespace:
        return SimpleNamespace(id=session_id, owner="someone-else")

    monkeypatch.setattr(target_reference_module, "read_record", read_record)
    with bound_caller_identity("alice"), pytest.raises(BadRequestError, match=r"^session s-1 is not yours$"):
        await ops.set_conversation_config("session", "s-1")
    with pytest.raises(NotFoundError, match="conversation config not found"):
        await ops.get_conversation_config("session", "s-1")


async def test_set_takes_a_session_target_of_the_caller(wired, monkeypatch):
    async def read_record(session_id: str) -> SimpleNamespace:
        return SimpleNamespace(id=session_id, owner="alice")

    monkeypatch.setattr(target_reference_module, "read_record", read_record)
    with bound_caller_identity("alice"):
        result = await ops.set_conversation_config("session", "s-1", multichannel=True)
    assert (result["target_kind"], result["target_name"], result["created"]) == ("session", "s-1", True)


async def test_set_refuses_an_unknown_placeholder(wired):
    with pytest.raises(BadRequestError, match="pairing_code"):
        await ops.set_conversation_config("agent", "assistant", greeting_template="hi {name}")


async def test_set_refuses_a_blank_greeting(wired):
    with pytest.raises(BadRequestError, match="greeting_template"):
        await ops.set_conversation_config("agent", "assistant", greeting_template="   ")


async def test_set_refuses_an_unknown_target_kind(wired):
    with pytest.raises(BadRequestError):
        await ops.set_conversation_config("robot", "assistant")


async def test_set_refuses_a_state_binding_on_an_agent_target(wired):
    # A door binding applies around a tool DISPATCH; an agent turn deposits none. An agent
    # config carrying one is refused at save (a 400), so the read path never serves a binding
    # an agent turn would silently ignore.
    from tai42_contract.states import StateBinding

    binding = StateBinding.model_validate({"states": [{"state": "status", "subject_expr": {"content": ".x"}}]})
    with pytest.raises(BadRequestError, match="state_binding"):
        await ops.set_conversation_config("agent", "assistant", state_binding=binding)


async def test_get_unknown_is_404(wired):
    with pytest.raises(NotFoundError, match="conversation config not found"):
        await ops.get_conversation_config("agent", "assistant")


async def test_get_malformed_kind_is_400(wired):
    with pytest.raises(BadRequestError, match="target_kind"):
        await ops.get_conversation_config("robot", "assistant")


async def test_delete_removes_then_404s(wired):
    await ops.set_conversation_config("agent", "assistant")
    removed = await ops.delete_conversation_config("agent", "assistant")
    assert removed == {"removed": True, "target_kind": "agent", "target_name": "assistant"}
    with pytest.raises(NotFoundError):
        await ops.delete_conversation_config("agent", "assistant")


@pytest.fixture
def gated_off(monkeypatch) -> None:
    """Backend OFF — the in-memory manager, so every config op refuses with the 501 the
    route ops give, before any store is touched."""
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: InMemoryConversationsManager(ConversationsSettings()))


async def test_list_gated_off_is_501(gated_off):
    with pytest.raises(NotSupportedError):
        await ops.list_conversation_configs()


async def test_get_gated_off_is_501(gated_off):
    with pytest.raises(NotSupportedError):
        await ops.get_conversation_config("agent", "assistant")


async def test_set_gated_off_is_501(gated_off, monkeypatch):
    # The model validates fine; the 501 is the backend gate, raised before the store.
    from tai42_skeleton.app import instance

    monkeypatch.setattr(instance, "_app", _FakeApp({"assistant"}, set()))
    with pytest.raises(NotSupportedError):
        await ops.set_conversation_config("agent", "assistant")


async def test_delete_gated_off_is_501(gated_off):
    with pytest.raises(NotSupportedError):
        await ops.delete_conversation_config("agent", "assistant")


# -- the target-config write service at the door -----------------------------------------------


def _tool_binding():
    from tai42_contract.states import StateBinding

    return StateBinding.model_validate(
        {"states": [{"state": "ghost", "subject_expr": {"content": ".x"}, "templates": ["t1"]}]}
    )


async def test_set_with_a_binding_naming_an_undeclared_state_is_not_found(wired, monkeypatch):
    from tai42_contract.states.errors import StateNotFoundError

    patch_saved_binding(monkeypatch, StateNotFoundError("state 'ghost' is not declared"))
    with pytest.raises(NotFoundError, match=r"^invalid conversation config: state 'ghost' is not declared$"):
        await ops.set_conversation_config("tool", "lookup", state_binding=_tool_binding())
    with pytest.raises(NotFoundError, match="conversation config not found"):
        await ops.get_conversation_config("tool", "lookup")


@pytest.mark.parametrize("fault_class", ["StatesError", "StatesNotConfiguredError"])
async def test_set_with_a_store_fault_during_the_binding_check_propagates(wired, monkeypatch, fault_class):
    from tai42_contract.states import errors as states_errors

    fault = getattr(states_errors, fault_class)("store down")
    patch_saved_binding(monkeypatch, fault)
    with pytest.raises(type(fault)) as caught:
        await ops.set_conversation_config("tool", "lookup", state_binding=_tool_binding())
    assert caught.value is fault


async def test_set_saves_the_binding_for_the_config_before_storing(wired, monkeypatch):
    calls = patch_saved_binding(monkeypatch, None)
    result = await ops.set_conversation_config("tool", "lookup", state_binding=_tool_binding())
    assert result["created"] is True
    assert calls == [(_tool_binding(), conversation_config_holder("tool", "lookup"))]


async def test_set_on_a_target_that_does_not_exist_is_refused_before_the_binding(wired, monkeypatch):
    # Target existence is the door's own rule: it runs before the write service attaches anything.
    calls = patch_saved_binding(monkeypatch, None)
    with pytest.raises(
        BadRequestError, match=r"^conversation config target tool 'probe-preset' is not a registered tool$"
    ):
        await ops.set_conversation_config("tool", "probe-preset", state_binding=_tool_binding())
    assert calls == []
