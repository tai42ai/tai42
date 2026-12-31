"""A failed operation puts its manifest patch and its env write back in one write, which one build judges."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any, cast

import pytest

import tai42_skeleton.interactions.settings  # noqa: F401  — registers the group that owns INTERACTIONS_
from tai42_skeleton.app.discarded_build import mark_discarded_build
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.marketplace.env_apply import EnvWrite
from tai42_skeleton.marketplace.errors import EnvRevertConflictError, InstallUnwindError
from tai42_skeleton.marketplace.manifest_patch import apply_provides
from tai42_skeleton.marketplace.unwind import _put_config_back, unwind_operation
from tai42_skeleton.settings.owned_settings import refuse_unknown_owned_applied_env

from .._worker_bus import enable_bus
from ..config.fake_pipeline import FakeConfigStore, FakeReloadAdmin, _service
from ._specs import make_spec

pytestmark = pytest.mark.usefixtures("writer_exit_edge")

# A key the version being undone reads, under a prefix the version before it owns.
_NEW_KEY = "INTERACTIONS_OF_THE_NEW_VERSION"
_BEFORE: dict[str, Any] = {"tools": [{"title": "kept", "module": "kept_mod"}]}


async def _starts(env: dict[str, str], **_: Any) -> None:
    """The build's audit of the env, as a start runs it."""
    try:
        refuse_unknown_owned_applied_env(env)
    except ValueError as refusal:
        mark_discarded_build(refusal)
        raise


def _landed(env: dict[str, str]) -> tuple[FakeConfigStore, Any]:
    """A store an operation left patched, and the undo of its patch."""
    document = copy.deepcopy(_BEFORE)
    undo = apply_provides(document, make_spec())
    return FakeConfigStore(manifest=document, env=env), undo


async def test_the_undo_drops_a_key_the_restored_version_does_not_know_in_the_write_that_restores_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store, undo = _landed({"KEPT": "1", _NEW_KEY: "v"})
    service, admin, bus = _service(store, admin=FakeReloadAdmin(build=_starts))

    await _put_config_back(service, store, undo, EnvWrite(values={_NEW_KEY: ("", "v")}))

    assert store.manifest == _BEFORE
    assert {key: value for key, value in store.env.items() if value} == {"KEPT": "1"}
    assert admin.calls == 1
    assert len(bus.publish_calls) == 1


async def test_an_undo_the_server_cannot_start_with_leaves_the_forward_state_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither half is written, the row stays the operation's and the environment points forward again."""
    enable_bus(monkeypatch)
    store, undo = _landed({"SETTING": "new", _NEW_KEY: "of another write"})
    patched = copy.deepcopy(store.manifest)
    service, _admin, bus = _service(store, admin=FakeReloadAdmin(build=_starts))

    undone: list[str] = []

    async def _restore_row() -> None:
        undone.append("row")

    change = SimpleNamespace(
        point_back=lambda: undone.append("environment:point-back"),
        point_forward=lambda: undone.append("environment:point-forward"),
        delete_new=lambda: undone.append("environment:delete-new"),
        restores_builds=True,
    )
    step_error = RuntimeError("the operation's own failure")
    with pytest.raises(InstallUnwindError, match=_NEW_KEY) as raised:
        await unwind_operation(
            step_error,
            change=cast("Any", change),
            restore_row=_restore_row,
            provides_undo=undo,
            env_written=EnvWrite(values={"SETTING": ("old", "new")}),
            written_folders=None,
            svc=service,
            cm=store,
        )

    assert isinstance(raised.value.unwind_error, UnstartableConfigError)
    assert "what the operation wrote stands; run it again or uninstall the plugin" in str(raised.value)
    assert undone == ["environment:point-back", "environment:point-forward"]
    assert store.manifest == patched
    assert store.env_writes == []
    assert bus.publish_calls == []


async def test_an_undo_over_a_key_another_write_replaced_writes_neither_half(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store, undo = _landed({"SETTING": "rotated"})
    patched = copy.deepcopy(store.manifest)
    service, admin, _bus = _service(store)

    with pytest.raises(EnvRevertConflictError, match="SETTING"):
        await _put_config_back(service, store, undo, EnvWrite(values={"SETTING": ("old", "new")}))

    assert store.manifest == patched
    assert store.env_writes == []
    assert admin.calls == 0


async def _undo_with(change: SimpleNamespace, service: Any, store: FakeConfigStore, undo: Any) -> InstallUnwindError:
    """The escalation of an undo whose ``change`` fails a step."""
    with pytest.raises(InstallUnwindError) as raised:
        await unwind_operation(
            RuntimeError("the operation's own failure"),
            change=cast("Any", change),
            restore_row=None,
            provides_undo=undo,
            env_written=EnvWrite(values={"SETTING": ("old", "new")}),
            written_folders=None,
            svc=service,
            cm=store,
        )
    return raised.value


def _fail() -> None:
    raise OSError("read-only file system")


async def test_an_undo_that_cannot_point_the_environment_back_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store, undo = _landed({"SETTING": "new"})
    patched = copy.deepcopy(store.manifest)
    service, admin, _bus = _service(store)

    raised = await _undo_with(SimpleNamespace(point_back=_fail), service, store, undo)

    assert str(raised.unwind_error) == "read-only file system"
    assert "the environment was left partially changed" in str(raised)
    assert (store.manifest, store.env_writes, admin.calls) == (patched, [], 0)


async def test_a_refused_undo_that_cannot_point_the_environment_forward_again_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store, undo = _landed({"SETTING": "new", _NEW_KEY: "of another write"})
    service, _admin, _bus = _service(store, admin=FakeReloadAdmin(build=_starts))

    raised = await _undo_with(SimpleNamespace(point_back=lambda: None, point_forward=_fail), service, store, undo)

    assert str(raised.unwind_error) == "read-only file system"
    assert "the environment was left partially changed" in str(raised)
    assert store.env_writes == []


async def test_an_undo_that_cannot_delete_the_new_build_says_the_change_was_undone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store, undo = _landed({"SETTING": "new"})
    service, _admin, _bus = _service(store)

    raised = await _undo_with(SimpleNamespace(point_back=lambda: None, delete_new=_fail), service, store, undo)

    assert store.manifest == _BEFORE
    assert "the change was undone; the plugin build and the skill folders it created were not all deleted" in str(
        raised
    )
