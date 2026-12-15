"""The kind's object over its sessions: one hold apart from another, and what it tells the platform of each failure."""

from __future__ import annotations

import asyncio
import gc
import weakref
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from pydantic import SecretStr
from tai42_contract.agent_kinds import Acknowledged, AcknowledgedTurn, ShutdownResult
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection
from tai42_contract.sandbox import ExecResult, SandboxError, SandboxExecTimeoutError

from tai42_agents.claude_code import ClaudeCodeKind
from tai42_agents.claude_code.engine.protocol import (
    CLAUDE_AGENT_SDK_VERSION,
    FailFrame,
    FatalFrame,
    HelloFrame,
    ShutdownResultFrame,
    TakenFrame,
)
from tai42_agents.claude_code.kind.credentials import CredentialPlacementError
from tai42_agents.claude_code.kind.delivery import ENGINE_ENDED, RELAY_KILLED, DeliveryEndedError

from ._kind_engine import HELLO, REFUSED, read, send
from ._session_runtime_fake import ExecCall, FakeExecHandle, FakeSessionRuntime, agent_template, exited
from ._waits import DEADLINE_SECONDS, until

pytestmark = pytest.mark.usefixtures("claude_deployment")

SIGNED_IN = {
    "claude_code": ResolvedConnection(
        id="c-1",
        connector_id="claude_code",
        shared=False,
        way="api_key",
        enabled_sub_services=[],
        credential=ConnectionCredential(access_token=None, fields={"anthropic_api_key": SecretStr("s")}),
    )
}


def session() -> FakeSessionRuntime:
    return FakeSessionRuntime(credentials=SIGNED_IN)


def run(scenario: Callable[[ClaudeCodeKind], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(asyncio.wait_for(scenario(ClaudeCodeKind()), DEADLINE_SECONDS))


async def next_relay(rt: FakeSessionRuntime) -> FakeExecHandle:
    return await asyncio.wait_for(rt.sandbox.started.get(), DEADLINE_SECONDS)


async def started(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> FakeExecHandle:
    """The relay to the engine that ``start`` found up, its ``attach`` read."""
    starting = asyncio.create_task(kind.start(rt))
    relay = await next_relay(rt)
    send(relay, HELLO)
    await starting
    assert (await read(relay))["type"] == "attach"
    return relay


async def shut_down(kind: ClaudeCodeKind, rt: FakeSessionRuntime, relay: FakeExecHandle) -> ShutdownResult:
    stopping = asyncio.create_task(kind.shutdown(rt))
    frame = await read(relay)
    assert frame["type"] == "shutdown"
    send(relay, ShutdownResultFrame(id=frame["id"], ok=True))
    relay.exit(0)
    return await stopping


# --- The holds ------------------------------------------------------------------------------


def test_a_build_writes_the_templates_files() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        await kind.build(rt, agent_template(instructions="Review."), None)
        assert rt.sandbox.files == {"CLAUDE.md": b"Review."}

    run(scenario)


def test_the_credentials_placed_before_the_start_reach_the_engine_it_brings_up() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        await kind.place_credentials(rt)
        relay = await started(kind, rt)
        assert (await read(relay))["type"] == "credentials"
        assert await shut_down(kind, rt, relay) == ShutdownResult(failure=None)
        assert rt.failures == []

    run(scenario)


def test_one_sessions_shutdown_leaves_anothers_relay() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt, other = session(), session()
        relay, others = await started(kind, rt), await started(kind, other)
        await shut_down(kind, rt, relay)
        assert not others.killed
        assert others.written.empty()
        await shut_down(kind, other, others)

    run(scenario)


def test_a_hold_the_platform_drops_is_not_kept() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        relay = await started(kind, rt)
        held = weakref.ref(rt)
        del rt
        gc.collect()
        assert held() is None
        await until(lambda: relay.killed)

    run(scenario)


def test_an_attach_tells_the_engine_what_the_log_holds_and_gives_its_state() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        acknowledged = Acknowledged(frame_id="life/9", turn=AcknowledgedTurn(turn=4, frame_id=None), asks=[])
        attaching = asyncio.create_task(kind.attach(rt, acknowledged))
        relay = await next_relay(rt)
        send(
            relay,
            HelloFrame(engine_id="life", sdk_version=CLAUDE_AGENT_SDK_VERSION, state="mid_turn", turn=4, unanswered=[]),
        )
        assert await attaching == "mid_turn"
        assert (await read(relay))["acknowledged"] == "life/9"
        await shut_down(kind, rt, relay)

    run(scenario)


def test_an_attach_no_engine_accepts_is_gone() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        attaching = asyncio.create_task(kind.attach(rt, Acknowledged(frame_id=None, turn=None, asks=[])))
        (await next_relay(rt)).exit(REFUSED)
        assert await attaching == "gone"
        assert rt.failures == []

    run(scenario)


# --- The failures ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("end", "message"),
    [
        (exited(2, "no space\n"), "failed (2): no space"),
        (SandboxExecTimeoutError(timeout_seconds=60, stdout_len=0, stderr_len=0), None),
    ],
)
def test_credentials_that_cannot_be_written_fail_the_session(end: ExecResult | SandboxError, message: str | None):
    def on_exec(call: ExecCall) -> ExecResult:
        if isinstance(end, SandboxError):
            raise end
        return end

    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        rt.sandbox.on_exec = on_exec
        await kind.place_credentials(rt)
        [(code, text)] = rt.failures
        assert code == "home_write_failed"
        assert text.endswith(message or str(end))

    run(scenario)


def test_a_credential_that_cannot_be_placed_is_raised() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = FakeSessionRuntime()
        with pytest.raises(CredentialPlacementError, match=r"^no model credential was handed: "):
            await kind.place_credentials(rt)
        assert rt.failures == []

    run(scenario)


async def _placing(kind: ClaudeCodeKind, rt: FakeSessionRuntime) -> tuple[asyncio.Task[None], FakeExecHandle, str]:
    """A placing that waits for the engine to have read the files, and the id of its frame."""
    relay = await started(kind, rt)
    placing = asyncio.create_task(kind.place_credentials(rt))
    frame = await read(relay)
    assert frame["type"] == "credentials"
    return placing, relay, frame["id"]


def test_a_placing_returns_once_the_engine_read_the_files() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        placing, relay, frame_id = await _placing(kind, rt)
        assert not placing.done()
        send(relay, TakenFrame(id=frame_id))
        await placing
        assert rt.failures == []
        await shut_down(kind, rt, relay)

    run(scenario)


def test_what_is_no_frame_fails_the_session_once_whoever_waits() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        placing, relay, _ = await _placing(kind, rt)
        relay.send(b"no frame\n")
        await placing
        await until(lambda: rt.failures)
        [(code, message)] = rt.failures
        assert code == "engine_protocol"
        assert "no frame" in message
        assert relay.killed
        assert rt.sandbox.started.empty()

    run(scenario)


@pytest.mark.parametrize("fatal", [None, "ValueError: no"], ids=["silent", "fatal"])
def test_an_engine_that_ends_under_the_hold_is_reported_gone_with_its_cause(fatal: str | None) -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        relay = await started(kind, rt)
        if fatal is not None:
            send(relay, FatalFrame(message=fatal))
        relay.exit(1)
        (await next_relay(rt)).exit(REFUSED)
        await until(lambda: rt.gone)
        assert rt.gone == [fatal or ENGINE_ENDED]
        assert rt.failures == []
        assert rt.sandbox.started.empty()

    run(scenario)


def test_a_relay_the_sandbox_kills_fails_the_session_and_is_the_last() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        placing, relay, _ = await _placing(kind, rt)
        relay.exit(137, output_truncated=True)
        await placing
        assert rt.failures == [("relay_killed", RELAY_KILLED)]
        assert rt.sandbox.started.empty()

    run(scenario)


def test_a_placing_whose_hold_lost_its_compute_raises() -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        placing, relay, _ = await _placing(kind, rt)
        rt.compute = None
        relay.exit(0)
        with pytest.raises(DeliveryEndedError, match=r"^session session-1 has no compute up$"):
            await placing
        assert rt.failures == []

    run(scenario)


@pytest.mark.parametrize(("raised", "cause"), [(RuntimeError("refused"), "refused"), (KeyError(), "KeyError")])
def test_an_act_that_raises_fails_the_session_with_its_cause(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raised: Exception, cause: str
) -> None:
    async def scenario(kind: ClaudeCodeKind) -> None:
        rt = session()
        relay = await started(kind, rt)
        failures: list[tuple[str, str]] = []

        async def fail(code: str, message: str) -> None:
            if code == "resume_failed":
                raise raised
            failures.append((code, message))

        monkeypatch.setattr(rt, "fail", fail)
        send(relay, FailFrame(seq=1, code="resume_failed", message="gone"))
        await until(lambda: failures)
        assert failures == [("engine_protocol", f"the engine's frames are read no further: {cause}")]
        assert relay.killed

    run(scenario)
    [record] = [record for record in caplog.records if record.levelname == "ERROR"]
    assert record.getMessage() == "session session-1: an act on the engine's frames failed"
    assert record.exc_info is not None
    assert record.exc_info[1] is raised
