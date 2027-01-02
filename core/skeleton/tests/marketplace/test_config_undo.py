"""A failed operation puts its manifest patch and its env write back in one write, which one build judges."""

from __future__ import annotations

import copy
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.app.bus.models import OpOutcome
from tai42_skeleton.app.discarded_build import mark_discarded_build
from tai42_skeleton.config.errors import UnstartableConfigError
from tai42_skeleton.marketplace.env_apply import EnvWrite
from tai42_skeleton.marketplace.errors import EnvRevertConflictError, InstallUnwindError
from tai42_skeleton.marketplace.manifest_patch import apply_provides
from tai42_skeleton.marketplace.unwind import (
    ENVIRONMENT_RESTORED,
    NEW_BUILD_KEPT,
    _put_config_back,
    unwind_operation,
)
from tai42_skeleton.settings.owned_settings import refuse_unknown_owned_applied_env

from .._worker_bus import enable_bus
from ..config.fake_pipeline import FakeConfigStore, FakeReloadAdmin, RecordingBus, _service
from ._specs import make_spec

import_module("tai42_skeleton.interactions.settings")  # registers the group that owns INTERACTIONS_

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


class _Undone:
    """The steps an undo ran, in order; ``fails`` names the ones that raise."""

    def __init__(self, *fails: str) -> None:
        self.steps: list[str] = []
        self._fails = fails

    def run(self, step: str) -> None:
        if step in self._fails:
            raise OSError(f"{step} failed")
        self.steps.append(step)

    def change(self) -> Any:
        return SimpleNamespace(
            point_back=lambda: self.run("environment:point-back"),
            point_forward=lambda: self.run("environment:point-forward"),
            delete_new=lambda: self.run("environment:delete-new"),
            made_builds=True,
            restores_builds=True,
        )

    async def restore_row(self) -> None:
        self.run("row:back")

    async def rerecord_row(self) -> None:
        self.run("row:forward")

    async def undo(
        self, service: Any, store: FakeConfigStore, provides_undo: Any, *, landed: bool = True, row: bool = True
    ) -> BaseException:
        """Undo a failed operation over ``store``; the error the operation then raises."""
        step_error = RuntimeError("the operation's own failure")
        try:
            await unwind_operation(
                step_error,
                landed=landed,
                change=self.change(),
                restore_row=self.restore_row if row else None,
                rerecord_row=self.rerecord_row if row else None,
                provides_undo=provides_undo,
                env_written=None if provides_undo is None else EnvWrite(values={"SETTING": ("old", "new")}),
                written_folders=None,
                svc=service,
                cm=store,
            )
        except InstallUnwindError as escalated:
            return escalated
        return step_error


def _notes(error: BaseException) -> list[str]:
    return getattr(error, "__notes__", [])


async def test_the_undo_builds_with_the_environment_and_the_row_put_back(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new"})
    undone = _Undone()

    async def _build(_env: dict[str, str], **_: Any) -> None:
        undone.run("build")

    service, _admin, _bus = _service(store, admin=FakeReloadAdmin(build=_build))

    raised = await undone.undo(service, store, provides_undo)

    assert undone.steps == ["environment:point-back", "row:back", "build", "environment:delete-new"]
    assert store.manifest == _BEFORE
    assert _notes(raised) == [ENVIRONMENT_RESTORED]


async def test_an_undo_the_server_cannot_start_with_leaves_the_forward_state_standing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither half is written, and the environment and the row go forward again."""
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new", _NEW_KEY: "of another write"})
    patched = copy.deepcopy(store.manifest)
    service, _admin, bus = _service(store, admin=FakeReloadAdmin(build=_starts))
    undone = _Undone()

    raised = await undone.undo(service, store, provides_undo)

    assert isinstance(raised, InstallUnwindError)
    assert isinstance(raised.unwind_error, UnstartableConfigError)
    assert _NEW_KEY in str(raised)
    assert "what the operation wrote stands; run it again or uninstall the plugin" in str(raised)
    assert undone.steps == ["environment:point-back", "row:back", "environment:point-forward", "row:forward"]
    assert store.manifest == patched
    assert store.env_writes == []
    assert bus.publish_calls == []


async def test_a_row_that_cannot_go_back_points_the_environment_forward_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new"})
    patched = copy.deepcopy(store.manifest)
    service, admin, _bus = _service(store)
    undone = _Undone("row:back")

    raised = await undone.undo(service, store, provides_undo)

    assert "row:back failed" in str(raised)
    assert "what the operation wrote stands; run it again or uninstall the plugin" in str(raised)
    assert undone.steps == ["environment:point-back", "environment:point-forward"]
    assert (store.manifest, store.env_writes, admin.calls) == (patched, [], 0)


@pytest.mark.parametrize("step", ["environment:point-forward", "row:forward"])
async def test_a_refused_undo_whose_environment_or_row_cannot_go_forward_again_says_so(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new", _NEW_KEY: "of another write"})
    service, _admin, _bus = _service(store, admin=FakeReloadAdmin(build=_starts))

    raised = await _Undone(step).undo(service, store, provides_undo)

    assert f"{step} failed" in str(raised)
    assert "the environment was left partially changed" in str(raised)
    assert store.env_writes == []


async def test_an_undo_a_worker_did_not_confirm_keeps_the_new_build(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new"})
    bus = RecordingBus(remotes=["serve-2"], remote_outcome=OpOutcome.missing)
    service, _admin, _bus = _service(store, bus=bus)
    undone = _Undone()

    raised = await undone.undo(service, store, provides_undo)

    assert undone.steps == ["environment:point-back", "row:back"]
    assert store.manifest == _BEFORE
    assert _notes(raised) == [ENVIRONMENT_RESTORED, NEW_BUILD_KEPT]


async def test_an_undo_whose_broadcast_raised_keeps_the_new_build_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new"})
    service, _admin, _bus = _service(store, bus=RecordingBus(publish_error=RuntimeError("the bus broke")))
    undone = _Undone()

    raised = await undone.undo(service, store, provides_undo)

    assert "the change was undone; not every worker is known to have loaded the config put back" in str(raised)
    assert undone.steps == ["environment:point-back", "row:back"]
    assert store.manifest == _BEFORE
    assert _notes(raised) == [NEW_BUILD_KEPT]


@pytest.mark.parametrize(
    ("landed", "steps", "notes"),
    [
        (True, ["environment:point-back"], [ENVIRONMENT_RESTORED, NEW_BUILD_KEPT]),
        (False, ["environment:point-back", "environment:delete-new"], [ENVIRONMENT_RESTORED]),
    ],
    ids=["stored", "never-stored"],
)
async def test_an_undo_that_writes_no_config_deletes_the_new_build_only_where_none_was_stored(
    monkeypatch: pytest.MonkeyPatch, landed: bool, steps: list[str], notes: list[str]
) -> None:
    enable_bus(monkeypatch)
    store, _provides_undo = _landed({})
    service, admin, _bus = _service(store)
    undone = _Undone()

    raised = await undone.undo(service, store, None, landed=landed, row=False)

    assert undone.steps == steps
    assert admin.calls == 0
    assert _notes(raised) == notes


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


async def test_an_undo_that_cannot_point_the_environment_back_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new"})
    patched = copy.deepcopy(store.manifest)
    service, admin, _bus = _service(store)
    undone = _Undone("environment:point-back")

    raised = await undone.undo(service, store, provides_undo)

    assert "the environment was left partially changed" in str(raised)
    assert undone.steps == []
    assert (store.manifest, store.env_writes, admin.calls) == (patched, [], 0)


async def test_an_undo_that_cannot_delete_the_new_build_says_the_change_was_undone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable_bus(monkeypatch)
    store, provides_undo = _landed({"SETTING": "new"})
    service, _admin, _bus = _service(store)

    raised = await _Undone("environment:delete-new").undo(service, store, provides_undo)

    assert store.manifest == _BEFORE
    assert "the change was undone; the plugin build and the skill folders it created were not all deleted" in str(
        raised
    )
