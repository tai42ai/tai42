"""The restart rule against the scripted process: each trigger, the one quiet moment, the manner, every failure."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeSDKClient, ProcessError, ResultError

from tai42_agents.claude_code.engine.credentials import Placement
from tai42_agents.claude_code.engine.options import build_options
from tai42_agents.claude_code.engine.protocol import ConnectionSignin, ReachTool, SettingSignin
from tai42_agents.claude_code.engine.restart import ClaudeCodeSubprocess, EngineActivity, SubprocessStart

from ._claude_sdk_fake import Connected, ScriptedClaude
from ._waits import let_run, until

LOST = RuntimeError("its messages ended")
CONVERSATION = "c0000000-0000-4000-8000-000000000001"
IDLE = EngineActivity(is_idle=True, work_open=False, turn_open=False, turn_held=False)
PLACEMENT = Placement(
    environment={"A_TOKEN": "one"},
    keys={},
    signin=ConnectionSignin(way="api_key", label="API key"),
    options={"model": "a-model"},
)
ON_LOGIN = replace(PLACEMENT, environment={}, signin=ConnectionSignin(way="login", label="Claude sign-in"))
REFRESHED = replace(PLACEMENT, environment={"A_TOKEN": "two"})


def _reach(*names: str) -> list[ReachTool]:
    return [ReachTool(name=name, description=f"{name} does it") for name in names]


class _Daemon:
    """What stands around the rule: the client, the engine's activity, the login's record."""

    def __init__(self) -> None:
        self.claude = ScriptedClaude()
        self.activity = IDLE
        self.login_has_failed = False
        self.starts: list[tuple[SubprocessStart, bool]] = []
        self.refusals: list[str] = []
        #: Where set, ``disconnect`` waits for it.
        self.may_end: asyncio.Event | None = None
        #: Where set, ``connect`` waits for it.
        self.may_connect: asyncio.Event | None = None
        #: Where set, a ``connect`` cancelled as it waits goes on until this, then raises ``leaves_connect_by``,
        #: or connects all the same where that is ``None``.
        self.may_leave_connect: asyncio.Event | None = None
        self.leaves_connect_by: BaseException | None = None
        self.client: ClaudeSDKClient | None = None
        self.subprocess = ClaudeCodeSubprocess(
            connect=self._connect,
            disconnect=self._disconnect,
            read_activity=lambda: self.activity,
            login_failed=lambda: self.login_has_failed,
        )

    async def _connect(self, start: SubprocessStart, *, in_turn: bool) -> bool:
        self.starts.append((start, in_turn))
        if start.placement.runs_on_login and self.login_has_failed:
            return False
        if self.may_connect is not None:
            try:
                await self.may_connect.wait()
            except asyncio.CancelledError:
                await self._leave_connect()
        options = build_options(
            start.placement.options,
            workspace=Path("/workspace"),
            home=Path("/home/sandbox"),
            credentials=start.placement.environment,
            cli_path="/opt/claude",
            write_log_line=lambda line: None,
            resume=CONVERSATION,
        )
        client = self.claude.client(options)
        try:
            await client.connect()
        except ResultError as error:
            self.refusals.append(str(error))
            return False
        self.client = client
        return True

    async def _leave_connect(self) -> None:
        """Go on as a client does whose connect is cancelled: its process ends first."""
        if self.may_leave_connect is None:
            raise asyncio.CancelledError
        await self.may_leave_connect.wait()
        if self.leaves_connect_by is not None:
            raise self.leaves_connect_by

    async def _disconnect(self) -> None:
        assert self.client is not None
        if self.may_end is not None:
            await self.may_end.wait()
        await self.client.disconnect()

    async def start(self, placement: Placement = PLACEMENT, *reach: str) -> None:
        """Connect the first subprocess, inside a turn that then ends."""
        self.subprocess.place(placement)
        assert await self.subprocess.connect_for_turn(_reach(*reach))

    @property
    def acts(self) -> list[str]:
        return [type(act).__name__ for act in self.claude.acts]

    @property
    def newest_options(self) -> Any:
        return [act.options for act in self.claude.acts if isinstance(act, Connected)][-1]


STARTED = ["Connected"]
RESTARTED = ["Connected", "Disconnected", "Connected"]


def _run(body: Callable[[_Daemon], Awaitable[None]]) -> None:
    async def run() -> None:
        daemon = _Daemon()
        try:
            await body(daemon)
        finally:
            if daemon.client is not None:
                await daemon.client.disconnect()

    asyncio.run(run())


# --- The triggers ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "placement",
    [
        REFRESHED,
        replace(PLACEMENT, keys={"A_KEY": "another key"}),
        replace(PLACEMENT, signin=SettingSignin(setting="A_SETTING")),
        replace(PLACEMENT, options={"model": "another-model"}),
    ],
    ids=["value", "key", "signin", "option"],
)
def test_another_placement_restarts_between_turns_on_it_and_on_the_reach_it_had(placement: Placement) -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start(PLACEMENT, "alpha")
        daemon.subprocess.place(placement)
        await daemon.subprocess.restart_between_turns()
        assert daemon.acts == RESTARTED
        start = SubprocessStart(placement=placement, reach=tuple(_reach("alpha")))
        assert daemon.starts[-1] == (start, False)
        assert daemon.subprocess.started == start
        assert daemon.subprocess.placement is placement

    _run(body)


def test_the_restart_resumes_the_conversation_with_the_new_values_and_options() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.place(replace(REFRESHED, options={"model": "another-model"}))
        await daemon.subprocess.restart_between_turns()
        options = daemon.newest_options
        assert (options.resume, options.model) == (CONVERSATION, "another-model")
        assert options.env["A_TOKEN"] == "two"
        assert options.env["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] == "1"

    _run(body)


def test_the_same_placement_again_restarts_nothing() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.place(replace(PLACEMENT, environment=dict(PLACEMENT.environment)))
        await daemon.subprocess.restart_between_turns()
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == STARTED

    _run(body)


def test_a_failed_login_ends_the_subprocess_and_the_next_turn_connects() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start(ON_LOGIN)
        daemon.login_has_failed = True
        await daemon.subprocess.restart_between_turns()
        assert daemon.acts == ["Connected", "Disconnected"]
        assert daemon.subprocess.started is None
        # Nothing runs, so nothing is due.
        await daemon.subprocess.restart_between_turns()
        assert [in_turn for _, in_turn in daemon.starts] == [True, False]

        assert not await daemon.subprocess.connect_for_turn([])
        daemon.login_has_failed = False
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == RESTARTED

    _run(body)


def test_a_login_that_failed_earlier_restarts_no_subprocess_on_another_credential() -> None:
    async def body(daemon: _Daemon) -> None:
        daemon.login_has_failed = True
        await daemon.start(PLACEMENT)
        await daemon.subprocess.restart_between_turns()
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == STARTED

    _run(body)


def test_a_reached_cost_limit_restarts_once_and_the_new_subprocess_is_not_due() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start(PLACEMENT, "alpha")
        daemon.subprocess.note_cost_limit()
        await daemon.subprocess.restart_between_turns()
        assert daemon.acts == RESTARTED
        assert daemon.subprocess.started == SubprocessStart(placement=PLACEMENT, reach=tuple(_reach("alpha")))
        await daemon.subprocess.restart_between_turns()
        assert await daemon.subprocess.connect_for_turn(_reach("alpha"))
        assert daemon.acts == RESTARTED

    _run(body)


@pytest.mark.parametrize("busy", [replace(IDLE, is_idle=False), replace(IDLE, work_open=True)], ids=["running", "work"])
def test_a_reply_after_a_reached_cost_limit_waits_for_the_quiet_moment(busy: EngineActivity) -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.note_cost_limit()
        daemon.activity = replace(busy, turn_open=True)
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == STARTED
        daemon.activity = replace(IDLE, turn_open=True)
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == RESTARTED

    _run(body)


@pytest.mark.parametrize("names", [["alpha", "beta"], ["beta"], []])
def test_a_reach_that_differs_by_a_name_restarts_before_the_turns_query(names: list[str]) -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start(PLACEMENT, "alpha")
        daemon.activity = replace(IDLE, turn_open=True)
        assert await daemon.subprocess.connect_for_turn(_reach(*names))
        assert daemon.acts == RESTARTED
        assert daemon.starts[-1] == (SubprocessStart(placement=PLACEMENT, reach=tuple(_reach(*names))), True)

    _run(body)


def test_a_reach_of_the_same_names_restarts_nothing() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start(PLACEMENT, "alpha", "beta")
        described_anew = [ReachTool(name="beta", description="new words"), *_reach("alpha")]
        assert await daemon.subprocess.connect_for_turn(described_anew)
        assert daemon.acts == STARTED

    _run(body)


# --- The moment -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "busy",
    [
        replace(IDLE, is_idle=False),
        replace(IDLE, work_open=True),
        replace(IDLE, turn_open=True),
        replace(IDLE, turn_held=True),
    ],
    ids=["running", "work", "turn", "held turn"],
)
def test_a_placement_waits_for_the_quiet_moment(busy: EngineActivity) -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.activity = busy
        daemon.subprocess.place(REFRESHED)
        await daemon.subprocess.restart_between_turns()
        assert daemon.acts == STARTED
        daemon.activity = IDLE
        await daemon.subprocess.restart_between_turns()
        assert daemon.acts == RESTARTED

    _run(body)


@pytest.mark.parametrize("busy", [replace(IDLE, is_idle=False), replace(IDLE, work_open=True)], ids=["running", "work"])
def test_a_changed_reach_read_while_busy_waits_for_a_later_turn_and_never_lands_between_turns(
    busy: EngineActivity,
) -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start(PLACEMENT, "alpha")
        daemon.activity = replace(busy, turn_open=True)
        assert await daemon.subprocess.connect_for_turn(_reach("beta"))
        assert daemon.acts == STARTED

        daemon.activity = IDLE
        await daemon.subprocess.restart_between_turns()
        assert daemon.acts == STARTED
        daemon.subprocess.place(REFRESHED)
        await daemon.subprocess.restart_between_turns()
        assert daemon.starts[-1][0].reach == tuple(_reach("alpha"))

        assert await daemon.subprocess.connect_for_turn(_reach("beta"))
        assert daemon.starts[-1][0].reach == tuple(_reach("beta"))
        assert daemon.acts == [*RESTARTED, "Disconnected", "Connected"]

    _run(body)


def test_a_placement_still_due_at_a_turn_restarts_before_its_query() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.place(REFRESHED)
        daemon.activity = replace(IDLE, turn_open=True)
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.starts[-1] == (SubprocessStart(placement=REFRESHED, reach=()), True)

    _run(body)


# --- With no subprocess ---------------------------------------------------------------------


def test_nothing_is_connected_between_turns_and_a_turn_connects_whatever_the_activity() -> None:
    async def body(daemon: _Daemon) -> None:
        daemon.subprocess.place(PLACEMENT)
        await daemon.subprocess.restart_between_turns()
        await daemon.subprocess.disconnect()
        assert daemon.acts == []
        daemon.activity = EngineActivity(is_idle=False, work_open=True, turn_open=True, turn_held=False)
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == STARTED

    _run(body)


def test_a_turn_before_any_placement_raises() -> None:
    async def body(daemon: _Daemon) -> None:
        assert daemon.subprocess.placement is None
        with pytest.raises(RuntimeError, match=r"^a turn came before any credentials frame$"):
            await daemon.subprocess.connect_for_turn([])

    _run(body)


def test_a_disconnect_ends_the_subprocess_once_and_the_next_turn_connects_another() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        await daemon.subprocess.disconnect()
        await daemon.subprocess.disconnect()
        assert daemon.acts == ["Connected", "Disconnected"]
        assert daemon.subprocess.started is None
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == RESTARTED

    _run(body)


def test_the_subprocess_held_is_ended_by_its_holder_alone() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.place(REFRESHED)
        async with daemon.subprocess.held() as end_subprocess:
            restarting = asyncio.create_task(daemon.subprocess.restart_between_turns())
            assert await _is_waiting(restarting)
            assert daemon.acts == STARTED
            await end_subprocess()
        await restarting
        assert daemon.acts == ["Connected", "Disconnected"]

    _run(body)


# --- A subprocess nothing more is read of ---------------------------------------------------


def test_a_lost_subprocess_ends_once_and_the_next_turn_waits_for_it_and_connects_another() -> None:
    async def body(daemon: _Daemon) -> None:
        daemon.subprocess.lose(LOST)
        await daemon.start()
        daemon.may_end = asyncio.Event()
        daemon.subprocess.lose(LOST)
        daemon.subprocess.lose(LOST)
        assert daemon.subprocess.started is None
        turn = asyncio.create_task(daemon.subprocess.connect_for_turn([]))
        assert await _is_waiting(turn)
        assert daemon.acts == STARTED
        daemon.may_end.set()
        assert await turn
        assert daemon.acts == RESTARTED

    _run(body)


@pytest.mark.parametrize("busy", [{}, {"turn_open": True}, {"turn_held": True}, {"turn_open": True, "turn_held": True}])
def test_the_work_a_lost_subprocess_left_open_raises_what_it_was_lost_by_with_no_turn_open_or_held(
    busy: dict[str, bool],
) -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.lose(LOST)
        daemon.activity = replace(IDLE, work_open=True, **busy)
        if busy:
            await daemon.subprocess.restart_between_turns()
        else:
            with pytest.raises(RuntimeError, match=str(LOST)):
                await daemon.subprocess.restart_between_turns()
        assert daemon.acts == ["Connected", "Disconnected"]

    _run(body)


def test_the_work_a_lost_subprocess_left_open_raises_it_at_the_next_turns_connect() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.lose(LOST)
        daemon.activity = replace(IDLE, work_open=True, turn_open=True)
        with pytest.raises(RuntimeError, match=str(LOST)):
            await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == ["Connected", "Disconnected"]

    _run(body)


def test_a_lost_subprocess_with_no_work_open_raises_nothing_and_the_next_ones_work_is_its_own() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.subprocess.lose(LOST)
        await daemon.subprocess.restart_between_turns()
        assert await daemon.subprocess.connect_for_turn([])
        daemon.activity = replace(IDLE, work_open=True)
        await daemon.subprocess.restart_between_turns()
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.acts == RESTARTED

    _run(body)


def test_a_subprocess_lost_under_its_holder_has_ended_once_the_holder_ended_it() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.may_end = asyncio.Event()
        async with daemon.subprocess.held() as end_subprocess:
            daemon.subprocess.lose(LOST)
            ending = asyncio.ensure_future(end_subprocess())
            assert await _is_waiting(ending)
            daemon.may_end.set()
            await ending
            assert daemon.acts == ["Connected", "Disconnected"]

    _run(body)


# --- A restart that fails -------------------------------------------------------------------


def test_a_resume_refused_between_turns_is_tried_once_and_leaves_the_next_turn_to_connect() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.claude.refuse_connect(f"No conversation found with session ID: {CONVERSATION}")
        daemon.subprocess.place(REFRESHED)
        await daemon.subprocess.restart_between_turns()
        await daemon.subprocess.restart_between_turns()
        assert daemon.refusals == [
            "Claude Code returned an error result: "
            f"No conversation found with session ID: {CONVERSATION} (exit code: 1)"
        ]
        assert daemon.starts[-1][1] is False
        assert daemon.acts == RESTARTED
        assert daemon.subprocess.started is None
        assert await daemon.subprocess.connect_for_turn([])
        assert daemon.newest_options.resume == CONVERSATION

    _run(body)


def test_a_connect_that_raises_is_the_callers_and_nothing_is_connected() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.claude.refuse_connect(ProcessError("Command failed", exit_code=3))
        daemon.subprocess.place(REFRESHED)
        with pytest.raises(ProcessError, match=r"^Command failed \(exit code: 3\)$"):
            await daemon.subprocess.restart_between_turns()
        assert daemon.subprocess.started is None

    _run(body)


def test_a_disconnect_that_raises_is_the_callers_and_nothing_connects_after_it() -> None:
    async def run() -> None:
        starts: list[SubprocessStart] = []

        async def connect(start: SubprocessStart, *, in_turn: bool) -> bool:
            starts.append(start)
            return True

        async def disconnect() -> None:
            raise OSError("the process did not end")

        subprocess = ClaudeCodeSubprocess(
            connect=connect, disconnect=disconnect, read_activity=lambda: IDLE, login_failed=lambda: False
        )
        subprocess.place(PLACEMENT)
        assert await subprocess.connect_for_turn([])
        subprocess.place(REFRESHED)
        with pytest.raises(OSError, match=r"^the process did not end$"):
            await subprocess.restart_between_turns()
        with pytest.raises(OSError, match=r"^the process did not end$"):
            await subprocess.connect_for_turn([])
        assert len(starts) == 1

    asyncio.run(run())


# --- Calls that meet ------------------------------------------------------------------------


def test_a_turn_that_meets_a_restart_waits_for_it_and_runs_on_it() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start()
        daemon.may_end = asyncio.Event()
        daemon.subprocess.place(REFRESHED)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(daemon.subprocess.restart_between_turns())
            await asyncio.sleep(0)
            turn = tasks.create_task(daemon.subprocess.connect_for_turn([]))
            await asyncio.sleep(0)
            assert daemon.acts == STARTED
            daemon.may_end.set()
        assert turn.result()
        assert daemon.acts == RESTARTED

    _run(body)


def test_a_placement_taken_while_a_turn_connects_restarts_after_the_turn() -> None:
    async def body(daemon: _Daemon) -> None:
        daemon.subprocess.place(PLACEMENT)
        daemon.may_connect = asyncio.Event()
        daemon.activity = replace(IDLE, turn_open=True)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(daemon.subprocess.connect_for_turn([]))
            await asyncio.sleep(0)
            daemon.subprocess.place(REFRESHED)
            tasks.create_task(daemon.subprocess.restart_between_turns())
            await asyncio.sleep(0)
            daemon.may_connect.set()
        assert daemon.acts == STARTED
        assert daemon.newest_options.env["A_TOKEN"] == "one"

        daemon.activity = IDLE
        await daemon.subprocess.restart_between_turns()
        assert daemon.newest_options.env["A_TOKEN"] == "two"

    _run(body)


def test_a_turn_stopped_while_the_subprocess_ends_lets_it_end_before_another_connects() -> None:
    async def body(daemon: _Daemon) -> None:
        await daemon.start(PLACEMENT, "alpha")
        daemon.may_end = asyncio.Event()
        stopped = asyncio.create_task(daemon.subprocess.connect_for_turn(_reach("beta")))
        await let_run(2)
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopped
        assert daemon.subprocess.started is None

        following = asyncio.create_task(daemon.subprocess.connect_for_turn(_reach("alpha")))
        await asyncio.sleep(0)
        assert daemon.acts == STARTED
        daemon.may_end.set()
        assert await following
        assert daemon.acts == RESTARTED

    _run(body)


async def _stop_a_connecting_turn(daemon: _Daemon) -> asyncio.Event:
    """Cancel a turn whose connect then takes until the event returned to leave."""
    daemon.subprocess.place(PLACEMENT)
    daemon.may_connect = asyncio.Event()
    may_leave = daemon.may_leave_connect = asyncio.Event()
    stopped = asyncio.create_task(daemon.subprocess.connect_for_turn([]))
    await until(lambda: daemon.starts)
    await asyncio.sleep(0)
    stopped.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopped
    assert daemon.subprocess.started is None
    daemon.may_connect = None
    return may_leave


async def _is_waiting(call: asyncio.Task[Any]) -> bool:
    await let_run(5)
    return not call.done()


def test_a_connect_that_was_stopped_ends_before_another_begins() -> None:
    async def body(daemon: _Daemon) -> None:
        daemon.leaves_connect_by = asyncio.CancelledError()
        may_leave = await _stop_a_connecting_turn(daemon)

        following = asyncio.create_task(daemon.subprocess.connect_for_turn([]))
        assert await _is_waiting(following)
        assert len(daemon.starts) == 1
        may_leave.set()
        assert await following
        assert daemon.acts == STARTED

    _run(body)


def test_a_disconnect_waits_for_the_end_of_a_connect_that_was_stopped() -> None:
    async def body(daemon: _Daemon) -> None:
        daemon.leaves_connect_by = asyncio.CancelledError()
        may_leave = await _stop_a_connecting_turn(daemon)

        ending = asyncio.create_task(daemon.subprocess.disconnect())
        assert await _is_waiting(ending)
        may_leave.set()
        await ending
        assert daemon.acts == []

    _run(body)


def test_a_connect_stopped_too_late_is_disconnected() -> None:
    async def body(daemon: _Daemon) -> None:
        (await _stop_a_connecting_turn(daemon)).set()
        await daemon.subprocess.disconnect()
        assert daemon.acts == ["Connected", "Disconnected"]

    _run(body)


def test_a_connect_that_fails_as_it_is_stopped_is_the_next_callers_failure() -> None:
    async def body(daemon: _Daemon) -> None:
        daemon.leaves_connect_by = OSError("it does not end")
        (await _stop_a_connecting_turn(daemon)).set()
        with pytest.raises(OSError, match=r"^it does not end$"):
            await daemon.subprocess.disconnect()

    _run(body)


async def _hold(daemon: _Daemon) -> None:
    async with daemon.subprocess.held():
        pass


@pytest.mark.parametrize(
    "call",
    [
        lambda daemon: daemon.subprocess.restart_between_turns(),
        lambda daemon: daemon.subprocess.connect_for_turn([]),
        lambda daemon: daemon.subprocess.disconnect(),
        _hold,
    ],
    ids=["restart", "turn", "disconnect", "held"],
)
def test_every_call_waits_for_the_end_of_a_subprocess_a_stopped_turn_connected(
    call: Callable[[_Daemon], Coroutine[Any, Any, Any]],
) -> None:
    async def body(daemon: _Daemon) -> None:
        may_leave = await _stop_a_connecting_turn(daemon)
        daemon.may_end = asyncio.Event()
        may_leave.set()
        following = asyncio.create_task(call(daemon))
        assert await _is_waiting(following)
        assert daemon.acts == STARTED
        daemon.may_end.set()
        await following
        assert daemon.acts[:2] == ["Connected", "Disconnected"]

    _run(body)
