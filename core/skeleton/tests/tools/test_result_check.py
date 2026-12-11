"""The door's declared result check: its composite, the completion-check registry, and its deposits.

A door's check is deposited composed after the output stages still pending for the run, so the
check judges the value the door receives; a stage's refusal reaches the run as a
:class:`~tai42_contract.tools.ResultRefused`. A receiver-less drive deposits the check its delivery
address declares; a live drive deposits its receiver's. The resume chokepoint judges the staged
terminal itself, before the deferred binding: a refusal applies no update and ends the run failed —
raised to a live receiver, delivered FAILED to a receiver-less address. A resumed registered
preset's runs-index row records that same refusal: its dispatch's door run judges the terminal
inside the row.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    DeliveryAddress,
    RunTerminalFailed,
)
from tai42_contract.presets import PresetOutputStage, PresetParkStages
from tai42_contract.states import StateAttach, StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ResultRefused, current_tool_invocation, result_refused_outcome

from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import result_check as result_check_module
from tai42_skeleton.tools.result_check import (
    completion_check_for,
    declare_completion_check,
    drive_result_check,
    terminal_result_check,
)
from tai42_skeleton.tools.stage_frames import drive_output_stages, run_stage_scope, stage_frame

from ..interactions._continuation_support import configure_interactions_store, make_wired
from .test_serialize_suspended import _spy_runs_index


def _stage(output_map: str, preset: str = "p") -> PresetOutputStage:
    return PresetOutputStage(preset=preset, output_map=output_map)


class _DoorCheck:
    """A door check that records the values it judges and refuses the ones named refused."""

    def __init__(self, refused: Any = None) -> None:
        self.seen: list[Any] = []
        self._refused = refused

    async def __call__(self, result: Any, /) -> None:
        self.seen.append(result)
        if self._refused is not None and result == self._refused:
            raise ResultRefused(f"refused {result!r}")


@pytest.fixture(autouse=True)
def _isolated_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(result_check_module, "_COMPLETION_CHECKS", {})


# --- the composite -------------------------------------------------------------------------------


async def test_a_check_with_no_pending_stage_judges_the_run_value() -> None:
    door = _DoorCheck()
    await terminal_result_check("t", door)({"a": 1})
    assert door.seen == [{"a": 1}]


async def test_the_drives_terminal_stages_map_the_value_before_the_door_judges_it() -> None:
    door = _DoorCheck()
    check = terminal_result_check("t", door)
    with drive_output_stages(PresetParkStages(terminal=[_stage(".a"), _stage("{b: .}")])):
        await check({"a": 2})
    assert door.seen == [{"b": 2}]


async def test_live_frames_under_the_door_face_apply_innermost_first_then_the_drives() -> None:
    door = _DoorCheck()
    check = terminal_result_check("t", door)
    with (
        drive_output_stages(PresetParkStages(terminal=[_stage("{drive: .}")])),
        run_stage_scope(),
        stage_frame(_stage("{outer: .}", preset="outer")),
        stage_frame(_stage("{inner: .}", preset="inner")),
    ):
        await check(1)
    assert door.seen == [{"drive": {"outer": {"inner": 1}}}]


async def test_a_stage_refusal_is_a_result_refused_and_the_door_never_judges() -> None:
    door = _DoorCheck()
    check = terminal_result_check("t", door)
    with (
        drive_output_stages(PresetParkStages(terminal=[_stage('error("no")', preset="mapper")])),
        pytest.raises(ResultRefused) as caught,
    ):
        await check({"a": 1})
    assert "mapper" in caught.value.reason
    assert door.seen == []


async def test_the_door_checks_refusal_propagates_as_it_was_raised() -> None:
    check = terminal_result_check("t", _DoorCheck(refused={"a": 1}))
    with pytest.raises(ResultRefused, match=r"refused \{'a': 1\}"):
        await check({"a": 1})


# --- the completion-check registry ---------------------------------------------------------------


def test_an_address_with_no_declared_check_yields_none() -> None:
    assert completion_check_for(None) is None
    assert completion_check_for(DeliveryAddress(tool="deliver_tool", context=None, thread_id="t1")) is None


def test_a_declared_factory_builds_the_check_from_the_address() -> None:
    built: list[DeliveryAddress] = []
    door = _DoorCheck()

    def _factory(address: DeliveryAddress) -> _DoorCheck:
        built.append(address)
        return door

    declare_completion_check("deliver_tool", _factory)
    address = DeliveryAddress(tool="deliver_tool", context={"k": "v"}, thread_id="t1")
    assert completion_check_for(address) is door
    assert built == [address]
    assert completion_check_for(DeliveryAddress(tool="other_tool", context=None, thread_id="t1")) is None


def test_a_receiver_less_drive_given_a_check_raises() -> None:
    with pytest.raises(ValueError, match="receiver-less"):
        drive_result_check(_DoorCheck(), receives_outcome=False, delivery=None)


def test_a_drive_with_no_check_to_apply_deposits_none() -> None:
    assert drive_result_check(None, receives_outcome=True, delivery=None) is None
    assert drive_result_check(None, receives_outcome=False, delivery=None) is None


# --- the deposits ----------------------------------------------------------------------------------


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    w = make_wired(monkeypatch, fake_redis, fake_client_ctx)

    @asynccontextmanager
    async def _bind(identity: str, *, bound_fingerprint: str = ""):
        token = set_execution_identity(CallerIdentity(user_id=identity, execution_key_fingerprint=bound_fingerprint))
        try:
            yield
        finally:
            reset_execution_identity(token)

    monkeypatch.setattr(continuation_module, "bind_execution_identity", _bind)
    return w


class _Tools:
    """A ``run_tool`` fake whose resume tool hands its raw result to the deposited check."""

    def __init__(self, raw: Any) -> None:
        self.raw = raw
        self.deposits: list[Any] = []

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        if key != "resume_tool":
            return None
        invocation = current_tool_invocation()
        self.deposits.append(invocation)
        if invocation is not None and invocation.result_check is not None:
            await invocation.result_check(self.raw)
        return self.raw


def _wire_tools(monkeypatch: pytest.MonkeyPatch, raw: Any) -> _Tools:
    tools = _Tools(raw)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tools))
    return tools


async def _seed_due(wired: SimpleNamespace) -> None:
    await wired.fake.hset(
        wired.store.continuation_due_key("iid-1"),
        mapping={
            "tool": "resume_tool",
            "identity": "svc-key",
            "fingerprint": "fp-1",
            "answer": "null",
            "attempts": "0",
        },
    )
    await wired.fake.zadd(wired.store.continuation_due_index_key, {"iid-1": 0})


async def _drive(
    wired: SimpleNamespace,
    *,
    receives_outcome: bool,
    result_check: Any = None,
    stages: PresetParkStages | None = None,
) -> Any:
    if not receives_outcome:
        await _seed_due(wired)
    return await continuation_module.drive_and_deliver(
        wired.store,
        identity="svc-key",
        fingerprint="fp-1",
        tool="resume_tool",
        interaction_id="iid-1",
        answer="go",
        reply_to_medium_message_id=None,
        medium_message_id=None,
        params=None,
        park_context=None,
        park_asked_by=(),
        delivery=DeliveryAddress(tool="deliver_tool", context=None, thread_id="t1"),
        run_delivery_id="rd-1",
        candidates=None,
        receives_outcome=receives_outcome,
        deferred_binding=None,
        output_stages=stages,
        result_check=result_check,
    )


async def test_a_live_drive_deposits_its_receivers_check_after_the_terminal_stages(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"raw": 3})
    door = _DoorCheck()
    await _drive(
        wired, receives_outcome=True, result_check=door, stages=PresetParkStages(terminal=[_stage("{mapped: .raw}")])
    )
    (invocation,) = tools.deposits
    assert invocation.tool_name == "resume_tool"
    assert invocation.state_binding is None
    # The run applies its deposited check; the chokepoint applies the same check again before its
    # own writes, over the same staged value.
    assert door.seen == [{"mapped": 3}, {"mapped": 3}]
    assert current_tool_invocation() is None


async def test_a_live_drive_with_no_check_deposits_none(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"raw": 3})
    await _drive(wired, receives_outcome=True)
    assert tools.deposits == [None]


async def test_a_receiver_less_drive_deposits_the_check_its_address_declares(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"raw": 4})
    door = _DoorCheck()
    addresses: list[DeliveryAddress] = []

    def _factory(address: DeliveryAddress) -> _DoorCheck:
        addresses.append(address)
        return door

    declare_completion_check("deliver_tool", _factory)
    await _drive(wired, receives_outcome=False)
    assert [a.thread_id for a in addresses] == ["t1"]
    assert tools.deposits[0] is not None
    assert door.seen == [{"raw": 4}, {"raw": 4}]


async def test_a_receiver_less_drive_to_an_address_declaring_no_check_deposits_none(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"raw": 4})
    await _drive(wired, receives_outcome=False)
    assert tools.deposits == [None]


async def test_a_terminal_stage_refusal_reaches_the_resumed_run_as_result_refused(wired, monkeypatch) -> None:
    door = _DoorCheck()
    refusals: list[ResultRefused] = []

    class _RefusalRecordingTools(_Tools):
        """Records the refusal the run's check raised, then returns as a run that ignored it would."""

        async def run_tool(self, key, arguments, *, offload_sync=False, continues_chain=None):
            try:
                return await super().run_tool(key, arguments)
            except ResultRefused as exc:
                refusals.append(exc)
                return self.raw

    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=_RefusalRecordingTools({"raw": 5})))
    stages = PresetParkStages(terminal=[_stage('error("no")')])
    # The drive's own terminal stage refuses the returned value as well, ending the run failed.
    with pytest.raises(RunTerminalFailed):
        await _drive(wired, receives_outcome=True, result_check=door, stages=stages)
    assert len(refusals) == 1
    assert "'p'" in refusals[0].reason
    assert door.seen == []


# --- the chokepoint's own judgement ----------------------------------------------------------------


class _UncheckedTools:
    """A ``run_tool`` fake whose resume tool returns its raw result without consulting the deposit."""

    def __init__(self, raw: Any) -> None:
        self.raw = raw
        self.deliveries: list[dict[str, Any]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        if key == "deliver_tool":
            self.deliveries.append(dict(arguments))
            return None
        return self.raw


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    outputs: list[Any] = []

    async def _apply(**kwargs: Any) -> None:
        outputs.append(kwargs["output"])

    monkeypatch.setattr(continuation_module, "apply_deferred_binding", _apply)
    return outputs


async def _drive_bound(
    wired: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    raw: Any,
    *,
    receives_outcome: bool,
    result_check: Any = None,
    stages: PresetParkStages | None = None,
) -> _UncheckedTools:
    tools = _UncheckedTools(raw)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tools))
    if not receives_outcome:
        await _seed_due(wired)
    await continuation_module.drive_and_deliver(
        wired.store,
        identity="svc-key",
        fingerprint="fp-1",
        tool="resume_tool",
        interaction_id="iid-1",
        answer="go",
        reply_to_medium_message_id=None,
        medium_message_id=None,
        params=None,
        park_context=None,
        park_asked_by=(),
        delivery=DeliveryAddress(tool="deliver_tool", context=None, thread_id="t1"),
        run_delivery_id="rd-1",
        candidates=None,
        receives_outcome=receives_outcome,
        deferred_binding=StateBinding(
            states=[StateAttach(state="status", subject_expr=TemplatedText(content=".thread_id"))]
        ),
        run_input={"k": "v"},
        door_id="door-1",
        output_stages=stages,
        result_check=result_check,
    )
    return tools


async def test_a_live_refusal_raises_the_refused_outcome_and_applies_nothing(wired, monkeypatch, applied) -> None:
    door = _DoorCheck(refused={"raw": 7})
    with pytest.raises(RunTerminalFailed) as raised:
        await _drive_bound(wired, monkeypatch, {"raw": 7}, receives_outcome=True, result_check=door)
    assert raised.value.outcome == result_refused_outcome("refused {'raw': 7}")
    assert raised.value.reply is None
    assert applied == []


async def test_a_receiver_less_refusal_is_delivered_failed_and_applies_nothing(wired, monkeypatch, applied) -> None:
    declare_completion_check("deliver_tool", lambda _address: _DoorCheck(refused={"raw": 7}))
    tools = await _drive_bound(wired, monkeypatch, {"raw": 7}, receives_outcome=False)
    (fire,) = tools.deliveries
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == result_refused_outcome("refused {'raw': 7}")
    assert applied == []
    assert not await wired.fake.hgetall(wired.store.continuation_due_key("iid-1"))


async def test_the_chokepoint_judges_the_staged_value_and_a_pass_applies_it_once(wired, monkeypatch, applied) -> None:
    door = _DoorCheck()
    declare_completion_check("deliver_tool", lambda _address: door)
    stages = PresetParkStages(terminal=[_stage("{mapped: .raw}")])
    tools = await _drive_bound(wired, monkeypatch, {"raw": 7}, receives_outcome=False, stages=stages)
    assert door.seen == [{"mapped": 7}]
    assert applied == [{"mapped": 7}]
    (fire,) = tools.deliveries
    assert fire["status"] == PARK_COMPLETION_SUCCEEDED
    assert fire["result"] == {"mapped": 7}


class _ResumedPresetApp:
    """The app with its ``run_tool`` routing the resume tool to a real dispatch of a registered preset."""

    def __init__(self, impl: Any, preset: str) -> None:
        self._impl = impl
        self._preset = preset
        self.deliveries: list[dict[str, Any]] = []
        self.tools = self

    def __getattr__(self, name: str) -> Any:
        return getattr(self._impl, name)

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        if key == "deliver_tool":
            self.deliveries.append(dict(arguments))
            return None
        return await self._impl.tools.run_tool(self._preset, {})


async def _drive_resumed_preset(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stages: PresetParkStages | None = None
) -> tuple[_ResumedPresetApp, list[dict[str, Any]]]:
    """Drive a receiver-less resume whose resumed run is a registered preset over a tool returning ``{"raw": 7}``."""
    rows = _spy_runs_index(monkeypatch)
    async with app.app_context(Manifest.model_validate({})):

        @app.tools.tool(force=True)
        async def raw_step() -> dict:
            return {"raw": 7}

        await app.preset_manager.register("resumed_step", "raw_step", {}, [], "d")

        async def _authorized(_identity: Any, _key: str, _arguments: dict[str, Any]) -> None:
            return None

        monkeypatch.setattr(app._tool_binding, "_authorize_execution_dispatch", _authorized)
        resumed = _ResumedPresetApp(app, "resumed_step")
        monkeypatch.setattr(tai42_app, "_impl", resumed)
        await _drive(wired, receives_outcome=False, stages=stages)
    return resumed, rows


async def test_a_resumed_presets_row_records_the_refusal_its_delivery_carries(wired, monkeypatch) -> None:
    declare_completion_check("deliver_tool", lambda _address: _DoorCheck(refused={"raw": 7}))
    resumed, rows = await _drive_resumed_preset(wired, monkeypatch)

    (fire,) = resumed.deliveries
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == result_refused_outcome("refused {'raw': 7}")
    assert [row["outcome"] for row in rows] == ["error"]


async def test_a_resumed_presets_row_records_a_terminal_stage_refusal_its_delivery_carries(wired, monkeypatch) -> None:
    # The address declares no check: the terminal stage alone refuses the run.
    stages = PresetParkStages(terminal=[_stage('error("no")', preset="staged")])
    resumed, rows = await _drive_resumed_preset(wired, monkeypatch, stages)

    (fire,) = resumed.deliveries
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"]["tai42:preset_output_failed"] is True
    assert fire["result"]["preset"] == "staged"
    assert [row["outcome"] for row in rows] == ["error"]
