"""Chained and nested ``tools_agent`` parks: a nested run's park chains and resumes
with its terminal, horizon inheritance and capping, re-park extension, and the
terminal-handling edge cases.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fakeredis import aioredis
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from tai42_contract.agent.base import PresetSpec
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    CHAINED_PARK_TOKEN_KEY,
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_REPARKED,
    PARK_COMPLETION_SUCCEEDED,
    ChainedResume,
    RunFailed,
    SuspendedInteraction,
    get_chained_resume,
    reset_chained_resume,
    set_chained_resume,
)
from tai42_contract.template import TemplatedText
from tai42_kit.interactions.park_adoption import is_chained_park_key
from tai42_kit.interactions.park_giveup import ParkGiveUpFailure, ParkGiveUpOutcome
from tai42_kit.interactions.park_index import (
    ENTRY_TTL_FLOOR_SECONDS,
    DriveInProgressError,
    ResolutionRecord,
    entry_ttl_seconds,
    step_id,
)
from tai42_kit.settings import reset_all_settings

from tai42_agents._internal.park import deliver_chained_park, detach_dead_chains
from tai42_agents._internal.park import persist as park_persist
from tai42_agents._internal.park.errors import AgentResumeParkEntryNotFoundError
from tai42_agents._internal.park.park_binding import agents_park_index
from tai42_agents._internal.park.resume import agent_resume
from tai42_agents._internal.park.resume_tool import agent_park_giveup_handler

from ._client_tool import client_tool
from ._tools_agent_park_support import (
    ScriptedChatModel,
    _agent,
    _ask_call,
    _AskStandIn,
    _NestedDriverStandIn,
    _preset_call,
    _tool_messages,
    _wire_tools_build,
)
from .conftest import bind_park_index


@pytest.fixture
def fake_park_redis(monkeypatch: pytest.MonkeyPatch) -> aioredis.FakeRedis:
    """Route the park index at a shared in-memory fakeredis and report the park Redis as
    configured (so a run is judged park-capable)."""
    redis = aioredis.FakeRedis(decode_responses=True)
    bind_park_index(monkeypatch, redis)
    return redis


@pytest.mark.parametrize(
    "resume_owner",
    [
        # A nested DRIVER (a nested-driver preset) binds its own continuation for the ask.
        "nested_driver_resume",
        # A nested agent RUN parked at its tool face: the receipt names no adoptable owner.
        None,
    ],
    ids=[
        "a nested driver raised under a different run's resume binding",
        "a nested run's tool face, no adoptable owner",
    ],
)
def test_tools_agent_chains_a_nested_runs_park_and_resumes_with_its_terminal(
    fake_park_redis: Any,
    monkeypatch: pytest.MonkeyPatch,
    app_tools: Any,
    resume_owner: str | None,
) -> None:
    # THE HEADLINE. A tool that drives a NESTED run which async-parks hands back a park the
    # platform resumes on that run's own path — ``agent_resume`` is never fired for it. The turn
    # neither adopts it nor gives up on it: it parks on the CALL, and when the nested run finally
    # reaches its terminal, the chain's delivery tool re-enters the loop with that terminal as
    # the tool's result and the turn finishes on it.
    saver = InMemorySaver()
    nested = _NestedDriverStandIn("i-nested", resume_owner)
    model = ScriptedChatModel([_preset_call(), AIMessage(content="the call approved it")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        receipt = await agent.run(
            presets=[preset],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-chained",
        )
        assert isinstance(receipt, SuspendedInteraction)
        # Parked on the CALL, not on the nested run's interaction: that park stays untouched and
        # resumes on its own path.
        (chain_token,) = receipt.interaction_ids
        assert is_chained_park_key(chain_token)
        assert nested.calls == 1
        assert await agents_park_index().read_entry("i-nested") is None
        entry = await agents_park_index().read_entry(chain_token)
        assert entry is not None
        assert entry["agent_name"] == "tools_agent"

        # The nested run reaches its terminal out of band and fires the chain's delivery tool
        # with the contract-generic completion payload.
        assert (
            await deliver_chained_park(
                chain_token=chain_token,
                result={"decision": "approved"},
                completion_id="c-1",
                status=PARK_COMPLETION_SUCCEEDED,
            )
            == "the call approved it"
        )
        # The model read the nested run's terminal AS the tool's result — a success result, not
        # an error — and answered on it.
        results = _tool_messages(model.seen[1])
        assert len(results) == 1
        assert results[0].status == "success"
        assert "approved" in results[0].content
        # The chained park finalizes like any other: a resolved tombstone, never an absent key.
        entry = await agents_park_index().read_entry(chain_token)
        assert entry is not None
        assert _is_resolved(entry)

    asyncio.run(go())


def test_two_chained_calls_in_one_super_step_resume_together(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # Two parking calls in ONE super-step are two CALLS, so two chained keys — never one park
    # both terminals would land on. They converge on the same barrier the platform's own
    # siblings use: the first terminal buffers, and only the second drives the turn on.
    saver = InMemorySaver()
    first = _NestedDriverStandIn("i-a", "nested_driver_resume")
    second = _NestedDriverStandIn("i-b", "nested_driver_resume")
    model = ScriptedChatModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "c1", "name": "driver_a", "args": {}},
                    {"id": "c2", "name": "driver_b", "args": {}},
                ],
            ),
            AIMessage(content="both calls are in"),
        ]
    )
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["a"] = first.base_tool()
    app_tools.client_tools["b"] = second.base_tool()
    app_tools.tool_runners["a"] = first.run
    app_tools.tool_runners["b"] = second.run

    agent = _agent()
    presets = [
        PresetSpec(name="driver_a", base_tool="a", description="Run driver a.", fixed_kwargs={}),
        PresetSpec(name="driver_b", base_tool="b", description="Run driver b.", fixed_kwargs={}),
    ]

    async def go() -> None:
        receipt = await agent.run(
            presets=presets, checkpoint_provider="redis", user_message=TemplatedText(content="go"), thread_id="t-two"
        )
        keys = receipt.interaction_ids
        assert len(set(keys)) == 2
        assert set(keys) == {first.chained_keys[0], second.chained_keys[0]}

        buffered = await deliver_chained_park(
            chain_token=keys[0], result="a done", completion_id="c-a", status=PARK_COMPLETION_SUCCEEDED
        )
        from tai42_contract.interactions import ResumeBuffered

        assert isinstance(buffered, ResumeBuffered)
        assert set(buffered.remaining_ids) == {keys[1]}
        assert (
            await deliver_chained_park(
                chain_token=keys[1], result="b done", completion_id="c-b", status=PARK_COMPLETION_SUCCEEDED
            )
            == "both calls are in"
        )
        # Each call's own terminal became its own tool result.
        results = sorted(message.content for message in _tool_messages(model.seen[1]))
        assert results == ["a done", "b done"]

    asyncio.run(go())


def test_the_delivery_tool_resumes_on_the_chain_payload_and_refuses_any_other_key(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # The chain fire every driver builds is ``{chain_token, result, status}`` (plus the id a
    # redelivery may carry); a key of another payload — the thread a completion fire carries — is
    # a signature error, raised before anything is resumed.
    saver = InMemorySaver()
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume")
    model = ScriptedChatModel([_preset_call(), AIMessage(content="the call approved it")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        receipt = await agent.run(
            presets=[preset],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-payload",
        )
        (chain_token,) = receipt.interaction_ids
        fire = {
            CHAINED_PARK_TOKEN_KEY: chain_token,
            "result": "the call said yes",
            "completion_id": "c-1",
            "status": PARK_COMPLETION_SUCCEEDED,
        }
        with pytest.raises(TypeError, match="thread_id"):
            await deliver_chained_park(**{**fire, "thread_id": "relay:r:a"})
        assert await deliver_chained_park(**fire) == "the call approved it"

    asyncio.run(go())


def test_a_chained_park_inherits_the_nested_asks_horizon(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # The caller's suspension should last exactly as long as the thing it waits on, so the
    # chained park's deadline is INHERITED from the ask the nested run is parked on.
    saver = InMemorySaver()
    deadline = datetime.now(UTC) + timedelta(hours=2)
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume", expiry_at=deadline)
    model = ScriptedChatModel([_preset_call(), AIMessage(content="unreached")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        receipt = await agent.run(
            presets=[preset],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-horizon",
        )
        assert receipt.expiry_at == deadline

    asyncio.run(go())


def test_a_chained_park_horizon_is_capped(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # Inheritance is not blind trust: a chained park has no ask of its own and nothing fires at
    # its deadline, so a nested run asking for an answer years away cannot pin a suspended agent
    # open that long. The cap is what bounds it, and a nested run carrying NO deadline takes the
    # cap too — a chained park is never unbounded.
    saver = InMemorySaver()
    monkeypatch.setattr(
        park_persist, "agents_limits_settings", lambda: SimpleNamespace(chained_park_horizon_cap_hours=1)
    )
    far = datetime.now(UTC) + timedelta(days=365)
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume", expiry_at=far)
    model = ScriptedChatModel([_preset_call(), AIMessage(content="unreached")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        receipt = await agent.run(
            presets=[preset], checkpoint_provider="redis", user_message=TemplatedText(content="go"), thread_id="t-cap"
        )
        capped = receipt.expiry_at
        assert capped is not None
        assert capped < far
        assert capped <= datetime.now(UTC) + timedelta(hours=1)

    asyncio.run(go())


def test_a_chained_park_horizon_reads_a_naive_inherited_deadline_as_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    # An inherited deadline crosses the delivery boundary (deliver_chained_park's expiry_at) as an
    # ISO string. Internal producers stamp UTC, but a malformed external fire could omit the offset,
    # and a naive value compared against the tz-aware clamp raises TypeError. It must be read as UTC
    # instead: the horizon only sizes how long the index holds the park (nothing fires AT it), so
    # the "clamped, never refused" contract holds and a cosmetically-off deadline never becomes an
    # endless redelivery of the re-park notice.
    monkeypatch.setattr(
        park_persist, "agents_limits_settings", lambda: SimpleNamespace(chained_park_horizon_cap_hours=24)
    )
    naive = (datetime.now(UTC) + timedelta(hours=1)).replace(tzinfo=None)
    horizon = park_persist.chained_park_horizon(naive.isoformat(), None)
    parsed = datetime.fromisoformat(horizon)
    assert parsed.tzinfo is not None
    # Read as UTC and, being inside the cap, kept as the inherited deadline.
    assert parsed == naive.replace(tzinfo=UTC)


def test_a_re_park_extends_the_chained_parks_inherited_horizon(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # The nested run answered its first ask and asked another one, further out. The waiting
    # caller's inherited horizon moves with it — the platform fires the re-park notice at the
    # chained binding, and the delivery tool extends the park's keys rather than resuming it.
    saver = InMemorySaver()
    monkeypatch.setattr(
        park_persist, "agents_limits_settings", lambda: SimpleNamespace(chained_park_horizon_cap_hours=24 * 365)
    )
    # A checkpoint retention past the extended deadline, so the extension is not clamped to it.
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES", str(90 * 24 * 60))
    reset_all_settings()
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume", expiry_at=datetime.now(UTC) + timedelta(hours=1))
    model = ScriptedChatModel([_preset_call(), AIMessage(content="unreached")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        receipt = await agent.run(
            presets=[preset],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-repark",
        )
        (chain_token,) = receipt.interaction_ids
        entry = await agents_park_index().read_entry(chain_token)
        assert entry is not None
        before = await fake_park_redis.ttl(f"agent:park:{chain_token}")

        # Past the park index's own backstop floor, so the extension is what sets the TTL.
        later = datetime.now(UTC) + timedelta(days=60)
        extended = await deliver_chained_park(
            chain_token=chain_token, status=PARK_COMPLETION_REPARKED, expiry_at=later.isoformat()
        )
        assert extended["status"] == "extended"
        # The park is still parked — a re-park notice resolves nothing — and now outlives the
        # NEW deadline. Its barrier moves with it, so the answer still finds both.
        assert await fake_park_redis.ttl(f"agent:park:{chain_token}") > before
        assert await fake_park_redis.ttl(f"agent:park:step:t-repark:{entry['superstep_id']}") > before
        assert not _is_resolved(await agents_park_index().read_entry(chain_token) or {})

    asyncio.run(go())


def test_a_re_park_notice_for_an_unparked_chain_is_benign(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # The FIRST park of a chained call always notifies before the waiting run has recorded its
    # own park (the nested run parks first, by construction), so a notice with nothing to extend
    # is the normal case, not an error.
    async def go() -> None:
        assert await deliver_chained_park(
            chain_token="tai42:chained-park:never-parked",
            status=PARK_COMPLETION_REPARKED,
            expiry_at=datetime.now(UTC).isoformat(),
        ) == {"status": "not_parked"}

    asyncio.run(go())


def test_a_re_park_notice_grows_a_detached_chain_tombstone(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # A chain the drive detached (released or dead) still receives re-park notices while the held
    # run keeps asking; the notice grows the tombstone so the eventual terminal still lands on it
    # rather than hunting a key that already dropped.
    monkeypatch.setattr(
        park_persist, "agents_limits_settings", lambda: SimpleNamespace(chained_park_horizon_cap_hours=24 * 365)
    )

    async def go() -> None:
        token = "tai42:chained-park:released"
        index = agents_park_index()
        await index.detach([token])
        before = await fake_park_redis.ttl(f"agent:park:{token}")
        later = datetime.now(UTC) + timedelta(days=60)

        extended = await deliver_chained_park(
            chain_token=token, status=PARK_COMPLETION_REPARKED, expiry_at=later.isoformat()
        )

        assert extended["status"] == "extended"
        grown = await fake_park_redis.ttl(f"agent:park:{token}")
        assert grown > before
        entry = await index.read_entry(token)
        assert entry is not None
        assert index.tombstone_kind(entry) == "detached"

    asyncio.run(go())


def test_a_failed_nested_terminal_re_enters_as_a_model_visible_tool_error(
    fake_park_redis: Any,
    monkeypatch: pytest.MonkeyPatch,
    app_tools: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The nested run failed. The waiting turn is resumed — never left parked — and what it is
    # resumed WITH is a tool ERROR the model reads, never a silent empty result and never a failure
    # payload dressed as the answer.
    saver = InMemorySaver()
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume")
    model = ScriptedChatModel([_preset_call(), AIMessage(content="I could not run that call")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        receipt = await agent.run(
            presets=[preset],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-failed",
        )
        (chain_token,) = receipt.interaction_ids
        with caplog.at_level(logging.WARNING):
            assert (
                await deliver_chained_park(chain_token=chain_token, completion_id="c-1", status=PARK_COMPLETION_FAILED)
                == "I could not run that call"
            )
        errors = _tool_messages(model.seen[1])
        assert len(errors) == 1
        assert errors[0].status == "error"
        assert "ended without a result" in errors[0].content
        assert "the call it waits on failed" in caplog.text

    asyncio.run(go())


@pytest.mark.parametrize("status", [None, "mystery"])
def test_a_fire_with_an_unknown_status_raises_and_leaves_the_park_live(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any, status: str | None
) -> None:
    # An unstamped fire or a value outside the contract's three words is a sender's defect: the
    # face refuses it before anything is buffered, never reading it as a failure.
    saver = InMemorySaver()
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume")
    model = ScriptedChatModel([_preset_call(), AIMessage(content="unreached")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    async def go() -> None:
        receipt = await _agent().run(
            presets=[
                PresetSpec(
                    name="driver_preset",
                    base_tool="nested_driver",
                    description="Run the nested driver.",
                    fixed_kwargs={},
                )
            ],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-unknown",
        )
        (chain_token,) = receipt.interaction_ids
        with pytest.raises(ValueError, match="unknown chain status"):
            await deliver_chained_park(chain_token=chain_token, completion_id="c-1", status=status)
        entry = await agents_park_index().read_entry(chain_token)
        assert entry is not None
        assert agents_park_index().tombstone_kind(entry) == "live"
        assert len(model.seen) == 1

    asyncio.run(go())


def test_a_terminal_for_a_chain_the_drive_never_parked_on_lands_benignly(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # The turn claimed a chained call and then DIED without parking on it — here the drive raises
    # after the nested run parked. The nested run will still fire its terminal at that key, so
    # the drive detaches it on the way out: the late fire lands on the benign already-resolved
    # path instead of hunting a park that will never exist.
    saver = InMemorySaver()
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume")
    model = ScriptedChatModel([_preset_call(), AIMessage(content="unreached")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    async def _persist_died(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the drive died")

    monkeypatch.setattr(agents_park_index(), "persist", _persist_died)

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        with pytest.raises(Exception, match="the drive died"):
            await agent.run(
                presets=[preset],
                checkpoint_provider="redis",
                user_message=TemplatedText(content="go"),
                thread_id="t-dead",
            )
        (chain_token,) = nested.chained_keys
        entry = await agents_park_index().read_entry(chain_token)
        assert entry is not None
        assert agents_park_index().tombstone_kind(entry) == "detached"
        # A late terminal reads the record-less detach tombstone and no-ops (None), instead of
        # raising into an endless redelivery against an absent key.
        assert (
            await deliver_chained_park(
                chain_token=chain_token, result="too late", completion_id="c-1", status=PARK_COMPLETION_SUCCEEDED
            )
            is None
        )

    asyncio.run(go())


def test_a_terminal_for_a_chain_still_being_recorded_keeps_its_retry(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # The other side of the same coin: an ABSENT entry is not proof the caller is gone — it can
    # be a terminal that beat the waiting run's own park-persist. Raising keeps the platform's
    # at-least-once ticket so the redelivery lands, instead of dropping the answer.
    async def go() -> None:
        with pytest.raises(AgentResumeParkEntryNotFoundError):
            await deliver_chained_park(
                chain_token="tai42:chained-park:not-yet",
                result="the answer",
                completion_id="c-1",
                status=PARK_COMPLETION_SUCCEEDED,
            )

    asyncio.run(go())


def test_a_terminal_with_no_chain_token_is_dropped_loudly(caplog: pytest.LogCaptureFixture) -> None:
    # Unroutable: it names no waiting run and no retry could ever land it, so it is dropped with
    # an error rather than raising into an endless redelivery.
    async def go() -> None:
        with caplog.at_level(logging.ERROR):
            assert await deliver_chained_park(
                chain_token=None, result="orphan", completion_id="c-9", status=PARK_COMPLETION_SUCCEEDED
            ) == {"status": "dropped"}
        assert "no chain_token" in caplog.text

    asyncio.run(go())


def test_an_unchained_run_still_refuses_a_nested_runs_park(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    # THE FALLBACK, unchanged. A run that cannot park binds no resume continuation, so its
    # dispatches chain nothing — there would be nothing to deliver a nested terminal to. The
    # nested run's park is refused to the MODEL as a tool error, the turn finishes on the model's
    # own next message, and this run records no park state at all.
    saver = InMemorySaver()
    nested = _NestedDriverStandIn("i-nested", "nested_driver_resume")
    model = ScriptedChatModel([_preset_call(), AIMessage(content="that call needs its own route")])
    _wire_tools_build(monkeypatch, model, saver)
    app_tools.client_tools["nested_driver"] = nested.base_tool()
    app_tools.tool_runners["nested_driver"] = nested.run

    agent = _agent()
    preset = PresetSpec(
        name="driver_preset", base_tool="nested_driver", description="Run the nested driver.", fixed_kwargs={}
    )

    async def go() -> None:
        # The astream face with NO completion bound binds no resume path at all.
        events = [
            event
            async for event in agent.astream(
                presets=[preset],
                checkpoint_provider="redis",
                user_message=TemplatedText(content="go"),
                thread_id="t-unchained",
            )
        ]
        assert events
        assert nested.calls == 1
        refusals = _tool_messages(model.seen[1])
        assert len(refusals) == 1
        assert refusals[0].status == "error"
        # The refusal names the door that was shut — nothing chained this call — but stays
        # store-name-free: it never echoes the expected owner (a public continuation name would
        # hand the model the exact string to name for a claim). Both properties compose here.
        assert "raised under a different run's resume binding" in refusals[0].content
        assert "nothing chained this call" in refusals[0].content
        assert "agent_resume" not in refusals[0].content
        assert "'nested_driver_resume'" not in refusals[0].content
        # Nothing of THIS run is parked or orphaned, and no chained key was ever minted.
        assert await agents_park_index().read_entry("i-nested") is None
        assert nested.chained_keys == []

    asyncio.run(go())


def _is_resolved(entry: Any) -> bool:
    return agents_park_index().tombstone_kind(entry) == "resolved"


# ---- the platform's give-up tells the waiter the agent's park captured --------------------------

_CALLER_KEY = "tai42:chained-park:the-caller"
_ABANDONED_OUTCOME = {"tai42:resume_abandoned": True}
_ABANDONED = ParkGiveUpFailure(
    _ABANDONED_OUTCOME,
    "Resume of interaction 'i-own' was abandoned",
    "ResumeAbandoned",
    ErrorKind.UNAVAILABLE,
    True,
)


class _RoutingRecordingAsk(_AskStandIn):
    """The async ask stand-in that also records the chained routing bound where its body runs."""

    def __init__(self, interaction_id: str) -> None:
        super().__init__(interaction_id)
        self.seen_chain_keys: list[str | None] = []

    def tool(self) -> Any:
        inner = super().tool()

        def ask() -> Any:
            routing = get_chained_resume()
            self.seen_chain_keys.append(None if routing is None else routing.chain_key)
            return inner.body()

        return client_tool("ask", ask, description="Ask the user and park.")


class _ProbeChainDeliver:
    """A test chain-delivery tool: records each fire (with the chain it continued) and returns ``reply``."""

    def __init__(self) -> None:
        self.fired: list[dict[str, Any]] = []
        self.reply: Any = "the caller handled the failure"

    def __call__(self, **payload: Any) -> Any:
        self.fired.append(payload)
        return self.reply


async def _park_under_caller(
    monkeypatch: pytest.MonkeyPatch, app_tools: Any, *, chained: bool
) -> tuple[_RoutingRecordingAsk, str]:
    saver = InMemorySaver()
    ask = _RoutingRecordingAsk("i-own")
    _wire_tools_build(monkeypatch, ScriptedChatModel([_ask_call(), AIMessage(content="unreached")]), saver)
    app_tools.client_tools["ask"] = ask.tool()
    token = set_chained_resume(
        ChainedResume(delivery_tool="probe_chain_deliver", chain_key=_CALLER_KEY, asked_by=("caller",))
        if chained
        else None
    )
    try:
        receipt = await _agent().run(
            tool_names=["ask"],
            checkpoint_provider="redis",
            user_message=TemplatedText(content="go"),
            thread_id="t-giveup",
        )
    finally:
        reset_chained_resume(token)
    assert isinstance(receipt, SuspendedInteraction)
    assert receipt.interaction_ids == ["i-own"]
    return ask, step_id(["i-own"])


@pytest.mark.parametrize("reply_failed", [False, True])
def test_the_give_up_fires_the_routing_the_agent_captured_at_its_run_face(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any, reply_failed: bool
) -> None:
    probe = _ProbeChainDeliver()
    probe.reply = RunFailed(outcome={"caller": "failed too"}) if reply_failed else "the caller handled the failure"
    app_tools.tool_runners["probe_chain_deliver"] = probe

    async def go() -> None:
        ask, step = await _park_under_caller(monkeypatch, app_tools, chained=True)
        # The ask's body ran under the agent's per-call dispatch scope, a FRESH key — not the
        # caller's: the give-up must tell the routing the agent captured at its run face.
        (per_call_key,) = ask.seen_chain_keys
        assert per_call_key is not None
        assert per_call_key != _CALLER_KEY

        handled = await agent_park_giveup_handler("i-own", _ABANDONED)

        assert probe.fired == [
            {"chain_token": _CALLER_KEY, "status": PARK_COMPLETION_FAILED, "result": _ABANDONED_OUTCOME}
        ]
        assert app_tools.run_tool_calls[-1]["continues_chain"] == ("caller",)
        assert handled == ParkGiveUpOutcome(probe.reply)
        record = await agents_park_index().read_resolution("t-giveup", step)
        assert record == ResolutionRecord("terminal", probe.reply)
        # A later sibling answer of that super-step replays the stored outcome with no drive.
        assert await agent_resume("i-own", "too late") == probe.reply
        assert len(probe.fired) == 1

    asyncio.run(go())


def test_the_give_up_of_an_unchained_park_finalizes_and_returns_the_failure(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    async def go() -> None:
        _ask, step = await _park_under_caller(monkeypatch, app_tools, chained=False)
        handled = await agent_park_giveup_handler("i-own", _ABANDONED)
        assert handled == ParkGiveUpOutcome(RunFailed(outcome=_ABANDONED_OUTCOME))
        assert app_tools.run_tool_calls == []
        assert await agents_park_index().read_resolution("t-giveup", step) == ResolutionRecord(
            "terminal", RunFailed(outcome=_ABANDONED_OUTCOME)
        )
        # A resolved tombstone replays its record value.
        assert await agent_park_giveup_handler("i-own", _ABANDONED) == ParkGiveUpOutcome(
            RunFailed(outcome=_ABANDONED_OUTCOME)
        )

    asyncio.run(go())


def test_the_give_up_raises_while_a_drive_holds_the_lease(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    async def go() -> None:
        _ask, step = await _park_under_caller(monkeypatch, app_tools, chained=True)
        await agents_park_index().claim("t-giveup", step).acquire()
        with pytest.raises(DriveInProgressError):
            await agent_park_giveup_handler("i-own", _ABANDONED)
        assert app_tools.run_tool_calls == []

    asyncio.run(go())


def test_a_give_up_a_live_drive_turns_away_leaves_its_record_for_the_next_pass(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch, app_tools: Any
) -> None:
    probe = _ProbeChainDeliver()
    app_tools.tool_runners["probe_chain_deliver"] = probe

    async def go() -> None:
        _ask, step = await _park_under_caller(monkeypatch, app_tools, chained=True)
        lease = await agents_park_index().claim("t-giveup", step).acquire()
        with pytest.raises(DriveInProgressError):
            await agent_park_giveup_handler("i-own", _ABANDONED)
        # Turned away: the park is neither resolved nor fired, so the next pass finds it as it was.
        assert await agents_park_index().read_resolution("t-giveup", step) is None
        assert probe.fired == []

        await lease.release()
        handled = await agent_park_giveup_handler("i-own", _ABANDONED)

        assert probe.fired == [
            {"chain_token": _CALLER_KEY, "status": PARK_COMPLETION_FAILED, "result": _ABANDONED_OUTCOME}
        ]
        assert handled == ParkGiveUpOutcome(probe.reply)

    asyncio.run(go())


def test_the_give_up_returns_none_for_a_park_it_does_not_own(
    fake_park_redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def go() -> None:
        assert await agent_park_giveup_handler("not-an-agent-park", _ABANDONED) is None
        await agents_park_index().detach(["tai42:chained-park:dead"])
        assert await agent_park_giveup_handler("tai42:chained-park:dead", _ABANDONED) is None
        bind_park_index(monkeypatch, None, configured=False)
        assert await agent_park_giveup_handler("i-own", _ABANDONED) is None

    asyncio.run(go())


def test_a_dead_chain_is_detached_sized_past_the_held_steps_deadline(fake_park_redis: Any) -> None:
    # A drive that claimed a chain and never parked on it detaches the key with the held step's
    # deadline the ledger recorded, so the tombstone outlasts the run that still fires the key
    # until that deadline — sized past the entry floor, not capped at it.
    far = datetime.now(UTC) + timedelta(days=40)

    async def go() -> None:
        await detach_dead_chains({"tai42:chained-park:dead": far})
        ttl = await fake_park_redis.ttl(agents_park_index().entry_key("tai42:chained-park:dead"))
        assert ttl > ENTRY_TTL_FLOOR_SECONDS
        assert abs(ttl - entry_ttl_seconds(far)) <= 5

    asyncio.run(go())
