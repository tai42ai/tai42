"""The ``conversation_target_config`` backup section — export/import round-trip, skip vs
overwrite, per-row model rejection, and the backend-off refusals."""

from __future__ import annotations

import pytest
from tai42_contract.conversations import TargetConversationConfig
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.backup.registry import BackupRegistry
from tai42_skeleton.conversations import target_config as store_module
from tai42_skeleton.conversations import target_config_backup as backup_module
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.target_config import ConversationTargetConfigStore, restore_target_config
from tai42_skeleton.conversations.target_config_backup import export_target_configs, import_target_configs

from .._fakes.binding_save_seam import patch_saved_binding
from .fake_config_redis import FakeConfigRedis


@pytest.fixture
def store(monkeypatch) -> ConversationTargetConfigStore:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeConfigRedis()
    monkeypatch.setattr(store_module, "client_ctx", client_ctx_yielding(fake))
    return ConversationTargetConfigStore(ConversationsSettings())


async def test_export_import_round_trip(store):
    await store.upsert(TargetConversationConfig(target_kind="agent", target_name="assistant", multichannel=True))
    await store.upsert(
        TargetConversationConfig(target_kind="tool", target_name="lookup", greeting_template="hi {pairing_code}")
    )
    exported = await export_target_configs()
    assert {(c["target_kind"], c["target_name"]) for c in exported["target_configs"]} == {
        ("agent", "assistant"),
        ("tool", "lookup"),
    }

    # Wipe and restore from the export.
    for kind, name in (("agent", "assistant"), ("tool", "lookup")):
        await store.delete(kind, name)
    report = await import_target_configs(exported, "skip")
    assert report.created == 2
    restored = await store.get("tool", "lookup")
    assert restored is not None
    assert restored.greeting_template == "hi {pairing_code}"


async def test_skip_leaves_an_existing_config_untouched(store):
    await store.upsert(TargetConversationConfig(target_kind="agent", target_name="assistant", multichannel=False))
    payload = {"target_configs": [{"target_kind": "agent", "target_name": "assistant", "multichannel": True}]}
    report = await import_target_configs(payload, "skip")
    assert report.details["skipped_existing"] == 1
    assert report.created == 0
    kept = await store.get("agent", "assistant")
    assert kept is not None
    assert kept.multichannel is False


async def test_overwrite_replaces_an_existing_config(store):
    await store.upsert(TargetConversationConfig(target_kind="agent", target_name="assistant", multichannel=False))
    payload = {"target_configs": [{"target_kind": "agent", "target_name": "assistant", "multichannel": True}]}
    report = await import_target_configs(payload, "overwrite")
    assert report.updated == 1
    updated = await store.get("agent", "assistant")
    assert updated is not None
    assert updated.multichannel is True


async def test_a_duplicate_pair_in_one_payload_under_skip_is_created_once(store):
    # Two rows carry the SAME (target_kind, target_name) in one payload: the first is created,
    # the second is seen as already-existing and skipped, not counted a second create silently
    # overwriting the first. The stored row is the FIRST one.
    payload = {
        "target_configs": [
            {"target_kind": "agent", "target_name": "assistant", "multichannel": True},
            {"target_kind": "agent", "target_name": "assistant", "multichannel": False},
        ]
    }
    report = await import_target_configs(payload, "skip")
    assert report.created == 1
    assert report.details["skipped_existing"] == 1
    stored = await store.get("agent", "assistant")
    assert stored is not None
    assert stored.multichannel is True


async def test_a_restore_that_fails_part_way_answers_the_configs_it_wrote(store, monkeypatch):
    async def _restore(config, *, store):
        if config.target_name == "second":
            raise ConnectionError("the store is down")
        await restore_target_config(config, store=store)

    monkeypatch.setattr(backup_module, "restore_target_config", _restore)
    registry = BackupRegistry()
    registry.register_section("configs", export_target_configs, import_target_configs)
    rows = [{"target_kind": "agent", "target_name": name} for name in ("first", "second", "third")]
    report = await registry.import_section("configs", {"target_configs": rows})
    assert (report.created, report.errors) == (1, ["the store is down"])
    assert await store.get("agent", "first") is not None
    assert await store.get("agent", "third") is None


async def test_a_malformed_row_is_rejected_per_row(store):
    payload = {
        "target_configs": [
            {"target_kind": "agent", "target_name": "good"},
            {"target_kind": "agent", "target_name": "bad", "greeting_template": "hi {name}"},
        ]
    }
    report = await import_target_configs(payload, "skip")
    assert report.created == 1
    assert report.skipped == 1
    assert len(report.errors) == 1
    assert await store.get("agent", "good") is not None
    assert await store.get("agent", "bad") is None


async def test_a_row_breaking_its_model_is_reported_naming_the_rule_never_the_row(store):
    payload = {"target_configs": [{"target_kind": "nope", "target_name": "x", "greeting_template": "s3cr3t"}]}
    report = await import_target_configs(payload, "skip")
    [error] = report.errors
    assert error.startswith("config ('nope', 'x'): ")
    assert "s3cr3t" not in error
    assert "input_value=" not in error
    assert "errors.pydantic.dev" not in error


async def test_a_missing_envelope_key_raises(store):
    with pytest.raises(ValueError, match="missing the required 'target_configs' key"):
        await import_target_configs({}, "skip")


async def test_export_is_empty_without_the_backend(monkeypatch):
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    assert await export_target_configs() == {"target_configs": []}


async def test_import_with_rows_refuses_without_the_backend(monkeypatch):
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    payload = {"target_configs": [{"target_kind": "agent", "target_name": "assistant"}]}
    with pytest.raises(RuntimeError, match="redis conversations backend"):
        await import_target_configs(payload, "skip")


async def test_import_empty_is_a_noop_without_the_backend(monkeypatch):
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    report = await import_target_configs({"target_configs": []}, "skip")
    assert report.created == 0
    assert report.errors == []


# -- the target-config write service on restore ---------------------------------------------------


def _row(name: str, state: str = "status") -> dict:
    return {
        "target_kind": "tool",
        "target_name": name,
        "state_binding": {"states": [{"state": state, "subject_expr": {"content": ".x"}, "templates": ["t1"]}]},
    }


async def test_a_bad_binding_is_a_per_row_refusal_and_a_good_one_attaches(store, monkeypatch):
    from tai42_contract.states.errors import StateNotFoundError

    calls = patch_saved_binding(
        monkeypatch,
        lambda b: StateNotFoundError("state 'ghost' is not declared") if b.states[0].state == "ghost" else None,
    )
    payload = {"target_configs": [_row("bad", "ghost"), _row("good")]}

    report = await import_target_configs(payload, "skip")

    assert report.errors == ["config ('tool', 'bad'): state 'ghost' is not declared"]
    assert report.skipped == 1
    assert report.created == 1
    assert len(calls) == 2
    assert await store.get("tool", "bad") is None
    assert await store.get("tool", "good") is not None


@pytest.mark.parametrize("fault_class", ["StatesError", "StatesNotConfiguredError"])
async def test_a_store_fault_during_the_binding_check_fails_the_section(store, monkeypatch, fault_class):
    from tai42_contract.states import errors as states_errors

    fault = getattr(states_errors, fault_class)("store down")
    patch_saved_binding(monkeypatch, lambda b: fault)

    with pytest.raises(type(fault), match="store down"):
        await import_target_configs({"target_configs": [_row("lookup")]}, "skip")
    assert await store.get("tool", "lookup") is None


async def test_a_preset_target_config_restores_before_its_preset_exists(store, monkeypatch):
    # The target's existence is the door's rule against the live registries, never the restore's:
    # a config whose target is a preset the server does not hold is stored, and its binding's
    # templates are attached, on a deployment that has no such preset yet.
    calls = patch_saved_binding(monkeypatch)

    report = await import_target_configs({"target_configs": [_row("probe-preset")]}, "skip")

    assert report.created == 1
    assert report.errors == []
    assert len(calls) == 1
    assert calls[0][0].states[0].templates == ["t1"]
    assert await store.get("tool", "probe-preset") is not None


async def test_a_binding_whose_jq_does_not_compile_is_a_per_row_refusal(store, monkeypatch):
    patch_saved_binding(monkeypatch, lambda b: ValueError("subject_expr is refused"))

    report = await import_target_configs({"target_configs": [_row("lookup")]}, "skip")

    assert report.errors == ["config ('tool', 'lookup'): subject_expr is refused"]
    assert report.skipped == 1
    assert await store.get("tool", "lookup") is None
