"""An ingress's check that a topic fires a hook: its hooks bound in name order, stopping at the first that binds.

* A topic whose hooks all bind passes, binding only its first hook and running no tool.
* A topic with a binding hook and a refusing one passes: the refusing hook's run is kept and
  refused by its own attempt.
* A topic whose hooks all refuse raises one refusal, every hook's text in name order joined by ``; ``.
* A one-hook topic whose hook refuses gives exactly that hook's text: the bind's, naming the
  ingress's door, or ``hook <name> is disabled``.
* A topic with no hooks passes.
"""

from __future__ import annotations

import pytest
from tai42_contract.hooks import HookParams
from tai42_contract.ownership import RecordDisabledError

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.authz import execution as execution_module
from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.hooks.managers.base_hooks_manager import TopicFiresNoHookError
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings

from .._fakes.ownership_check import set_ownership_gate


def _gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    gate_off = AccessControlSettings(enable=False)
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: gate_off)
    set_ownership_gate(monkeypatch, enable=False)


def _gate_on_recording_binds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Access control ON, each key built acting as itself; answers the keys bound, in order."""
    bound: list[str] = []

    async def _build(key: str, *, bound_fingerprint: str) -> CallerIdentity:
        bound.append(key)
        return CallerIdentity(user_id=key, principal=key, key_fingerprint=bound_fingerprint)

    gate_on = AccessControlSettings(enable=True)
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: gate_on)
    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(execution_module, "build_execution_identity", _build)
    return bound


def _keyed(name: str) -> HookParams:
    key = f"k-{name}"
    return HookParams(owner=key, name=name, topic="t", tool="ok", runs_as=key, runs_as_fingerprint=f"fp-{key}")


def _keyless(name: str) -> HookParams:
    return HookParams(owner="deployment", name=name, topic="t", tool="ok")


async def test_a_topic_whose_hooks_all_bind_passes_binding_its_first_hook(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound = _gate_on_recording_binds(monkeypatch)
    app = make_app()
    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(_keyed("b"))
    await manager.register(_keyed("a"))

    await manager.assert_topic_fires_a_hook("t", door="hook")

    assert bound == ["k-a"]
    assert app.tools.runs == []


async def test_a_topic_with_a_binding_hook_beside_a_refusing_one_passes(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound = _gate_on_recording_binds(monkeypatch)
    app = make_app()
    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(_keyless("a-keyless"))
    await manager.register(_keyed("b-good"))
    await manager.register(_keyed("c-good"))

    await manager.assert_topic_fires_a_hook("t", door="hook")

    assert bound == ["k-b-good"]
    assert app.tools.runs == []


async def test_a_topic_whose_hooks_all_refuse_raises_every_refusal_in_name_order(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_on_recording_binds(monkeypatch)
    make_app()
    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(_keyless("b-keyless"))
    disabled = _keyed("a-off").model_copy(update={"enabled": False})
    await manager.register(disabled)

    with pytest.raises(TopicFiresNoHookError) as refused:
        await manager.assert_topic_fires_a_hook("t", door="hook")

    assert str(refused.value) == ("hook a-off is disabled; the hook door's identity cannot be bound: it names no key")
    assert refused.value.status == 503
    assert list(refused.value.refusals) == ["a-off", "b-keyless"]
    assert isinstance(refused.value.refusals["a-off"], RecordDisabledError)
    assert isinstance(refused.value.refusals["b-keyless"], IdentityBindError)


async def test_a_one_hook_topic_whose_key_does_not_bind_gives_the_bind_s_text(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_on_recording_binds(monkeypatch)
    make_app()
    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(_keyless("keyless"))

    with pytest.raises(TopicFiresNoHookError) as refused:
        await manager.assert_topic_fires_a_hook("t", door="trigger-link")

    assert str(refused.value) == "the trigger-link door's identity cannot be bound: it names no key"


async def test_a_one_hook_topic_whose_hook_is_disabled_gives_its_name(
    make_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gate_off(monkeypatch)
    make_app()
    manager = InMemoryHooksManager(HooksSettings())
    await manager.register(HookParams(owner="deployment", name="h1", topic="t", tool="ok", enabled=False))

    with pytest.raises(TopicFiresNoHookError, match=r"^hook h1 is disabled$"):
        await manager.assert_topic_fires_a_hook("t", door="hook")


async def test_a_topic_with_no_hooks_passes(make_app, monkeypatch: pytest.MonkeyPatch) -> None:
    _gate_off(monkeypatch)
    make_app()
    manager = InMemoryHooksManager(HooksSettings())

    await manager.assert_topic_fires_a_hook("t", door="hook")
