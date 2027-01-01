"""A hook fires AS its runs_as key, or it does not fire.

* A record naming no key binds the deployment with access control off and is refused by the
  bind with it on — never run unbounded.
* Each hook of a fan-out binds its OWN key inside its own task, never a sibling's.
* The binding is released when the fire ends, including on a refusal.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, acting_identity, acting_principal
from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.caller_identity import gate_on_with_built_keys
from .._fakes.hook_runs import MarkRecorder
from ..access_control.conftest import FakeAccessControlPg, install_access_control_stores
from ..access_control.conftest import FakeRedis as AcFakeRedis


def _record_bound_keys(app) -> list[tuple[str, str | None]]:
    """Wrap the fake tool runner so each dispatch records ``(tool, the key
    bound at that moment)`` — what a fire actually runs as, observed from inside it."""
    seen: list[tuple[str, str | None]] = []
    original = app.tools.run_tool

    async def recording_run_tool(
        name, tool_input, *, offload_sync=False, extras=None, raise_failed_result=False, retry=None
    ):
        identity = get_execution_identity()
        seen.append((name, identity.user_id if identity is not None else None))
        await asyncio.sleep(0)  # yield so co-scheduled hooks interleave
        return await original(name, tool_input, offload_sync=offload_sync, extras=extras)

    app.tools.run_tool = recording_run_tool
    return seen


# -- a record with no key ---------------------------------------------------------


async def test_a_keyless_hook_fires_as_the_deployment_with_access_control_off(
    hook_runs, make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No refusal of the hook's own stands ahead of the bind: the bind binds the deployment.
    set_execution_gate(monkeypatch, enable=False)
    app = make_app()
    manager = hook_runs.use_in_memory_manager()
    await manager.register(HookParams(owner="deployment", name="h", topic="t", target_kind="tool", target_name="ok"))
    seen = _record_bound_keys(app)

    await manager.on_event("t", {})
    await hook_runs.drain()

    assert seen == [("ok", "deployment")]


async def test_a_keyless_hook_is_refused_by_the_bind_with_access_control_on(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    keyless = HookParams(owner="deployment", name="h", topic="t", target_kind="tool", target_name="noop")
    with pytest.raises(IdentityBindError) as refused:
        await InMemoryHooksManager._run_hook(
            keyless, {}, door="hook", idempotency_key="run-1", mark_acted=MarkRecorder()
        )
    assert str(refused.value) == "the hook door's identity cannot be bound: it names no key"
    assert app.tools.runs == []


async def test_a_keyless_hook_in_a_fan_out_fails_only_its_own_run(
    hook_runs, make_app, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    # The refusal is the run's recorded failure: the rest of the topic still fires, and the
    # failure is logged rather than swallowed.
    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="k-fire",
            name="good",
            topic="t",
            target_kind="tool",
            target_name="ok",
            runs_as="k-fire",
            runs_as_fingerprint="fp-k-fire",
        )
    )
    await manager.register(
        HookParams(owner="deployment", name="bad", topic="t", target_kind="tool", target_name="boom")
    )

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {})
        await hook_runs.drain()

    assert [name for name, _ in app.tools.runs] == ["ok"]
    assert any(
        "the hook door's identity cannot be bound: it names no key" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
    )


# -- one key per hook, per task ------------------------------------------------


async def test_each_fired_hook_runs_under_its_own_key(hook_runs, make_app, monkeypatch: pytest.MonkeyPatch) -> None:
    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="k-a",
            name="a",
            topic="t",
            target_kind="tool",
            target_name="tool_a",
            runs_as="k-a",
            runs_as_fingerprint="fp-k-a",
        )
    )
    await manager.register(
        HookParams(
            owner="k-b",
            name="b",
            topic="t",
            target_kind="tool",
            target_name="tool_b",
            runs_as="k-b",
            runs_as_fingerprint="fp-k-b",
        )
    )
    await manager.register(
        HookParams(
            owner="k-c",
            name="c",
            topic="t",
            target_kind="tool",
            target_name="tool_c",
            runs_as="k-c",
            runs_as_fingerprint="fp-k-c",
        )
    )
    seen = _record_bound_keys(app)

    await manager.on_event("t", {})
    await hook_runs.drain()

    # Each hook ran under exactly the key its own record names: a contextvar set inside
    # a task is invisible to its siblings, so no key bleeds across.
    assert dict(seen) == {"tool_a": "k-a", "tool_b": "k-b", "tool_c": "k-c"}


async def test_each_fired_hook_has_the_acting_value_of_its_own_key(
    hook_runs, make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    manager = hook_runs.use_in_memory_manager()
    for name, key in (("first", "k-a"), ("second", "k-b"), ("third", "k-a")):
        await manager.register(
            HookParams(
                owner=key,
                name=name,
                topic="t",
                target_kind="tool",
                target_name=name,
                runs_as=key,
                runs_as_fingerprint=f"fp-{key}",
            )
        )
    seen: dict[str, str | None] = {}

    async def run_tool(name, tool_input, *, offload_sync=False, extras=None, raise_failed_result=False, retry=None):
        seen[name] = acting_identity()

    app.tools.run_tool = run_tool

    await manager.on_event("t", {})
    await hook_runs.drain()

    assert None not in seen.values()
    assert seen["first"] == seen["third"] != seen["second"]
    assert acting_identity() is None


async def test_a_fired_hook_acts_as_the_owner_of_its_key(hook_runs, make_app, monkeypatch: pytest.MonkeyPatch) -> None:
    gate_on_with_built_keys(monkeypatch, lambda key: "alice")
    app = make_app()
    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="alice",
            name="hook",
            topic="t",
            target_kind="tool",
            target_name="tool_a",
            runs_as="k-a",
            runs_as_fingerprint="fp-k-a",
        )
    )
    seen: list[str | None] = []

    async def run_tool(name, tool_input, *, offload_sync=False, extras=None, raise_failed_result=False, retry=None):
        seen.append(acting_principal())

    app.tools.run_tool = run_tool

    await manager.on_event("t", {})
    await hook_runs.drain()

    assert seen == ["alice"]
    assert acting_principal() is None


async def test_a_hooks_key_is_bound_only_for_its_own_dispatch(
    hook_runs, make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="k-a",
            name="a",
            topic="t",
            target_kind="tool",
            target_name="tool_a",
            runs_as="k-a",
            runs_as_fingerprint="fp-k-a",
        )
    )
    seen = _record_bound_keys(app)

    assert get_execution_identity() is None
    await manager.on_event("t", {})
    await hook_runs.drain()
    assert seen == [("tool_a", "k-a")]
    # Released with the fire: the fan-out leaves nothing bound behind it.
    assert get_execution_identity() is None


async def test_the_binding_is_released_after_a_failing_fire(hook_runs, make_app) -> None:
    app = make_app(raise_tools={"boom"})
    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="k-a",
            name="bad",
            topic="t",
            target_kind="tool",
            target_name="boom",
            runs_as="k-a",
            runs_as_fingerprint="fp-k-a",
        )
    )

    await manager.on_event("t", {})
    await hook_runs.drain()

    assert [name for name, _ in app.tools.runs] == ["boom"]
    assert get_execution_identity() is None


async def test_an_outer_binding_does_not_reach_the_hooks(hook_runs, make_app, monkeypatch: pytest.MonkeyPatch) -> None:
    # The door binds the LINK's key around the fan-out, but each hook re-binds its own
    # inside its task — a hook is never fired under the door's key.
    from tai42_skeleton.authz.execution import bind_execution_identity

    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="k-hook",
            name="a",
            topic="t",
            target_kind="tool",
            target_name="tool_a",
            runs_as="k-hook",
            runs_as_fingerprint="fp-k-hook",
        )
    )
    seen = _record_bound_keys(app)

    async with bind_execution_identity("k-link", bound_fingerprint="fp-link", door="schedule", owner=None):
        await manager.on_event("t", {})
        await hook_runs.drain()
        # The door's own binding is intact once the fan-out returns.
        outer = get_execution_identity()
        assert outer is not None
        assert outer.user_id == "k-link"

    assert seen == [("tool_a", "k-hook")]


# -- a key that can no longer carry authority ---------------------------------


async def test_a_fire_whose_key_no_longer_exists_is_refused_and_isolated(
    hook_runs, monkeypatch: pytest.MonkeyPatch, make_app, caplog
) -> None:
    # The identity is built from the key's live grants, so deleting a key denies its
    # hook's next fire with no cascade, while the sibling with a live key still runs.
    app = make_app()
    pg = FakeAccessControlPg()
    pg.add_policy("k-live", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-k-live"})
    install_access_control_stores(monkeypatch, pg, AcFakeRedis())
    set_execution_gate(monkeypatch, enable=True)

    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="k-live",
            name="live",
            topic="t",
            target_kind="tool",
            target_name="tool_live",
            runs_as="k-live",
            runs_as_fingerprint="fp-k-live",
        )
    )
    await manager.register(
        HookParams(
            owner="k-deleted",
            name="gone",
            topic="t",
            target_kind="tool",
            target_name="tool_gone",
            runs_as="k-deleted",
            runs_as_fingerprint="fp-k-deleted",
        )
    )

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {})
        await hook_runs.drain()

    assert [name for name, _ in app.tools.runs] == ["tool_live"]
    assert any("gone" in record.getMessage() for record in caplog.records if record.levelno == logging.ERROR)
    assert get_execution_identity() is None


async def test_a_revoke_remint_of_the_runs_as_key_is_denied_not_run_as_admin(
    hook_runs, monkeypatch: pytest.MonkeyPatch, make_app, caplog
) -> None:
    # ``svc`` (fingerprint F1) is revoked and the SAME user_id reminted admin-shaped
    # with a fresh F2: the record's F1 no longer matches, so the fire is DENIED at the
    # bind and the reminted key never inherits the old record's fire.
    app = make_app()
    pg = FakeAccessControlPg()
    pg.add_policy("svc", scopes=["hooks"], policy_data={KEY_FINGERPRINT_CLAIM: "F1"})
    install_access_control_stores(monkeypatch, pg, AcFakeRedis())
    set_execution_gate(monkeypatch, enable=True)

    manager = hook_runs.use_in_memory_manager()
    await manager.register(
        HookParams(
            owner="svc",
            name="h",
            topic="t",
            target_kind="tool",
            target_name="tool_svc",
            runs_as="svc",
            runs_as_fingerprint="F1",
        )
    )
    # A normal fire under the unrevoked key still runs — the fingerprint matches.
    await manager.on_event("t", {})
    await hook_runs.drain()
    assert [name for name, _ in app.tools.runs] == ["tool_svc"]

    # Revoke + remint the same user_id as the admin-shaped key with a fresh fingerprint.
    pg.policies = [p for p in pg.policies if p["user_id"] != "svc"]
    pg.add_policy("svc", scopes=["*"], policy_data={KEY_FINGERPRINT_CLAIM: "F2"})

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {})
        await hook_runs.drain()

    # The tool did NOT run again: the fire was denied, not executed as the reminted admin.
    assert [name for name, _ in app.tools.runs] == ["tool_svc"]
    assert any(
        "the hook door's identity cannot be bound: its key no longer matches the bound identity" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.ERROR
    )
    assert get_execution_identity() is None


# -- the condition renders inside the fire's bind ----------------------------------------------


def _real_renderer(app, monkeypatch: pytest.MonkeyPatch):
    """Render through the app's real template manager and use check, over records the test stages."""
    from tai42_skeleton.app import instance

    from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file

    records = stage_gated_stored_files(monkeypatch)
    app.storage.resource_manager = instance.app.storage.resource_manager
    return records, stage_stored_file


async def test_a_hook_s_private_stored_condition_renders_as_its_key_on_an_event_fire(
    hook_runs, make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .._fakes.caller_identity import bound_caller_identity

    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    records, put = _real_renderer(app, monkeypatch)
    put(records, "jq/gate", ".ready", owner="k-x")
    manager = hook_runs.use_in_memory_manager()
    with bound_caller_identity("k-x"):
        await manager.register(
            HookParams(
                owner="k-x",
                name="gated",
                topic="t",
                target_kind="tool",
                target_name="ok",
                runs_as="k-x",
                runs_as_fingerprint="fp-k-x",
                condition=TemplatedText(id="jq/gate"),
            )
        )
    seen = _record_bound_keys(app)

    await manager.on_event("t", {"ready": True})
    await hook_runs.drain()

    assert seen == [("ok", "k-x")]


async def test_a_stored_condition_out_of_the_hook_key_s_reach_fails_the_fire(
    hook_runs, make_app, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    from .._fakes.caller_identity import bound_caller_identity

    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    records, put = _real_renderer(app, monkeypatch)
    put(records, "jq/gate", ".ready", owner="k-x", visibility="shared", shared_with=["k-y"])
    manager = hook_runs.use_in_memory_manager()
    with bound_caller_identity("k-y"):
        await manager.register(
            HookParams(
                owner="k-y",
                name="borrowed",
                topic="t",
                target_kind="tool",
                target_name="ok",
                runs_as="k-y",
                runs_as_fingerprint="fp-k-y",
                condition=TemplatedText(id="jq/gate"),
            )
        )
    records.own("jq/gate", "k-x")

    with caplog.at_level(logging.ERROR):
        await manager.on_event("t", {"ready": True})
        await hook_runs.drain()

    assert app.tools.runs == []
    assert any("Template 'jq/gate' not found" in record.getMessage() for record in caplog.records)


async def test_an_inline_condition_written_as_a_template_registers_and_fires_as_it_renders(
    hook_runs, make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .._fakes.caller_identity import bound_caller_identity

    gate_on_with_built_keys(monkeypatch)
    app = make_app()
    _real_renderer(app, monkeypatch)
    manager = hook_runs.use_in_memory_manager()
    with bound_caller_identity("k-x"):
        await manager.register(
            HookParams(
                owner="k-x",
                name="templated",
                topic="t",
                target_kind="tool",
                target_name="ok",
                runs_as="k-x",
                runs_as_fingerprint="fp-k-x",
                condition=TemplatedText(content="{% if true %}.ready{% endif %}"),
            )
        )
        with pytest.raises(ValueError, match=r"^hook 'broken': condition is not a renderable template: "):
            await manager.register(
                HookParams(
                    owner="k-x",
                    name="broken",
                    topic="t",
                    target_kind="tool",
                    target_name="ok",
                    runs_as="k-x",
                    runs_as_fingerprint="fp-k-x",
                    condition=TemplatedText(content="{{ oops"),
                )
            )
    seen = _record_bound_keys(app)

    await manager.on_event("t", {"ready": True})
    await hook_runs.drain()

    assert seen == [("ok", "k-x")]
