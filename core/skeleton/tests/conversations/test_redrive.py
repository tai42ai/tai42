"""Intake commit-recovery and the re-drive of a record stranded mid-turn (message and event families)."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from tai42_contract.conversations import ThreadQueueOverflowError
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, MemoryAppended
from tai42_skeleton.conversations.record_locale import RecordLocaleMixin
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn import target as target_module
from tai42_skeleton.conversations.turn_handing import TurnHanding

from .conftest import (
    BlockingTool,
    EchoTool,
    FakeChannel,
    FakeManager,
    _all_record_ids,
    _channel_route,
    _create_stranded_intake,
    _intake_record,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    create_record,
    echo,
    serve_tool,
)
from .delivery_harness import pass_delivery_lease
from .stranded_event_records import accepted_event_record, strand_event_record


async def test_thread_overflow_writes_no_state_so_the_provider_retry_succeeds(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_THREAD_QUEUE_DEPTH", "1")
    caps_module._CAPS_CACHE.clear()
    agent = BlockingTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    first = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "one",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)

    # The thread's only slot is taken, so the next message is refused LOUDLY...
    with pytest.raises(ThreadQueueOverflowError):
        await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "two",
            "PID2",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
    # ...with ZERO state written: the dedupe pair is unclaimed, so the refusal is
    # honestly retriable.
    assert await store.get_inbound_owner("twilio", "PID2") is None
    assert await _all_record_ids(store) == [first]

    agent.release.set()
    await _settle()

    # The retry after the thread drains is a genuinely fresh attempt, not a dedupe hit
    # on a message that never ran.
    retry = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "two",
        "PID2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert retry != first
    assert agent.calls == ["one", "two"]
    record = await store.get_record(retry)
    assert record is not None
    assert record.answer == "echo: two"
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_a_failed_persist_leaves_the_inbound_pair_unclaimed(conversations_env, monkeypatch):
    # The record is persisted BEFORE the claim on every accept path, so a store failure
    # cannot burn the 48h idempotency slot on a message with nothing behind it.
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    _wire_tool(monkeypatch, echo)

    async def _boom(self, record, **kwargs):
        raise RuntimeError("redis is down")

    monkeypatch.setattr(records_module.ConversationRecordStore, "create_record", _boom)
    store = _store()

    # One accept per admission verdict: admitted, shed with a paid reply, shed silently.
    for provider_message_id in ("PID1", "PID2", "PID3"):
        with pytest.raises(RuntimeError, match="redis is down"):
            await intake_module.accept(
                "twilio",
                "+15550001111",
                "+15550002222",
                "+15550002222",
                "hi",
                provider_message_id,
                medium_message_id=None,
                reply_to_medium_message_id=None,
            )
        assert await store.get_inbound_owner("twilio", provider_message_id) is None
    # The admitted attempt also gave its FIFO reservation back rather than leaking it.
    assert caps_module.get_turn_caps()._thread_waiters == {}


async def test_an_indeterminate_inbound_claim_is_resolved_not_left_at_intake(conversations_env, monkeypatch):
    # The commit point: the create's EVAL — the record and the claim in one step — is APPLIED
    # and only its reply is lost. The pair is now committed to this record, so the provider's
    # redelivery dedupes to it forever — the accept must resolve it before it re-raises, never
    # leave it stranded at intake.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    _wire_tool(monkeypatch, echo)
    store = _store()
    create_record = records_module.ConversationRecordStore.create_record

    lost: list[str] = []

    async def _create_then_lose_the_reply(self, record, **kwargs):
        owner = await create_record(self, record, **kwargs)
        if not lost:
            lost.append(record.message_id)
            raise TimeoutError("the reply never came back")
        return owner

    monkeypatch.setattr(records_module.ConversationRecordStore, "create_record", _create_then_lose_the_reply)

    with pytest.raises(TimeoutError):
        await intake_module.accept(
            "twilio",
            "+15550001111",
            "+15550002222",
            "+15550002222",
            "hi",
            "PID-lost",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
    await _settle()

    owner = await store.get_inbound_owner("twilio", "PID-lost")
    assert owner is not None
    record = await store.get_record(owner)
    assert record is not None
    # Resolved with the client-safe error outcome and delivered, not left ``accepted``.
    assert record.delivery_status is not DeliveryStatus.ACCEPTED
    assert record.answer_status == "error"
    assert [send.message for send in channel.sends] == [built_in_text("error")]
    # And the FIFO slot the accept reserved was given back.
    assert caps_module.get_turn_caps()._thread_waiters == {}


async def test_a_racing_duplicate_accept_leaves_one_record_and_releases_its_slot(conversations_env, monkeypatch):
    # Two accepts of the SAME provider message id that both got past the redelivery
    # fast-path read: the atomic claim arbitrates them, and the loser owns nothing.
    agent = EchoTool()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    serve_tool(monkeypatch, agent)
    store = _store()
    caps = caps_module.get_turn_caps()
    thread_id = "bridge:line:+15550002222"

    async def _attempt(message_id: str) -> str:
        inbound = intake_module._Inbound(
            route=_channel_route(target_kind="tool"),
            channel="twilio",
            message_id=message_id,
            thread_id=thread_id,
            client_address="+15550002222",
            text="hi",
            provider_message_id="PID1",
            medium_message_id=None,
        )
        return await intake_module._accept_for_turn(store, inbound)

    winner = await _attempt("winner")
    loser = await _attempt("loser")

    assert winner == "winner"
    assert loser == "winner"  # the loser answers with the id the pair is committed to
    assert await _all_record_ids(store) == ["winner"]
    # Only the winner's reservation stands; the loser handed its slot straight back.
    assert caps._thread_waiters[thread_id] == 1

    await _settle()

    assert thread_id not in caps._thread_waiters
    assert len(agent.calls) == 1


async def test_a_settings_reload_mid_accept_does_not_leak_the_reserved_slot(conversations_env, monkeypatch):
    # A reload rebuilds the caps, and the turn must keep running against the instance its
    # slot was reserved on: released on any other one, the reservation would sit on the old
    # instance forever and permanently narrow the thread's FIFO.
    agent = EchoTool()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    serve_tool(monkeypatch, agent)
    reserving_caps = caps_module.get_turn_caps()

    create_record = records_module.ConversationRecordStore.create_record

    async def _reload_then_create(self, record, **kwargs):
        # The reload lands after the reservation and before the turn is scheduled.
        caps_module._CAPS_CACHE.clear()
        return await create_record(self, record, **kwargs)

    monkeypatch.setattr(records_module.ConversationRecordStore, "create_record", _reload_then_create)

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert agent.calls == [("hi", "bridge:line:+15550002222")]
    assert reserving_caps is not caps_module.get_turn_caps()
    assert reserving_caps._thread_waiters == {}


async def test_redrive_claims_and_adopts_a_record_stranded_before_its_claim(conversations_env, monkeypatch):
    # Crash between persisting the intake record and claiming the pair: nobody owns the
    # pair, so the re-drive claims it on the record's behalf and adopts the record.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")

    await redrive_module.redrive_accepted()
    await _settle()

    assert await store.get_inbound_owner("twilio", "PID1") == "stranded"
    record = await store.get_record("stranded")
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == built_in_text("error")
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert channel.sends  # the error outcome reached the client
    # The turn is NOT re-run: it dispatches authorized tools under a real runs_as key,
    # so re-running it could repeat a real-world side effect.
    assert agent.calls == []


async def test_redrive_of_a_record_stranded_mid_dispatch_takes_its_hand_over_back(conversations_env, monkeypatch):
    # A model call's turn lost mid-dispatch cannot tell whether the call wrote the lines it was handed: the re-drive
    # keeps no target action, so the lines and the message are owed to the next turn.
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), FakeChannel())
    serve_tool(monkeypatch, EchoTool())
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    assert await store.claim_inbound("twilio", "PID1", "stranded") == "stranded"
    stamp = MemoryAppended(target_kind="tool", target_name="echo", lines={"earlier": ["user"]})
    await store.mark_turn_handed(
        "stranded", TurnHanding(target=("tool", "echo"), unseen_pending=[], memory_appended=stamp)
    )

    await redrive_module.redrive_accepted()
    await _settle()

    record = await store.get_record("stranded")
    assert record is not None
    assert record.answer_status == "error"
    assert record.target_action is None
    assert record.memory_appended is None


async def test_redrive_of_a_record_stranded_mid_turn_fails_it_and_never_reruns_the_turn(conversations_env, monkeypatch):
    # Crash mid-turn: the intake lease has lapsed and the record already owns its claim, so
    # the re-drive adopts it and terminally fails it rather than running the agent again.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    assert await store.claim_inbound("twilio", "PID1", "stranded") == "stranded"

    await redrive_module.redrive_accepted()
    await _settle()

    record = await store.get_record("stranded")
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert [n.message for n in channel.sends] == [built_in_text("error")]
    assert agent.calls == []


async def test_a_stranded_turn_whose_languages_cannot_be_read_is_ended_with_the_built_in_line(
    conversations_env, monkeypatch, caplog
):
    channel = FakeChannel()
    worded = _channel_route(reply_texts=reply_texts_in("es", error="Algo salió mal."), locale="es", target_kind="tool")
    _wire(monkeypatch, FakeManager(worded), channel)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")

    async def unreadable(self: object, thread_id: str) -> str | None:
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(RecordLocaleMixin, "get_thread_locale", unreadable)
    with caplog.at_level(logging.ERROR):
        await redrive_module.redrive_accepted()
    await _settle()

    record = await store.get_record("stranded")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert [n.message for n in channel.sends] == [built_in_text("error")]
    (failure,) = [entry for entry in caplog.records if "its conversation's languages" in entry.getMessage()]
    assert failure.exc_info is not None


async def test_a_stranded_turn_uses_the_route_reply_texts_error_when_set(conversations_env, monkeypatch):
    # The stranded-turn repair resolves the record's route best-effort, so the participant sees the
    # route's own ``reply_texts.error`` — the same custom reply a live failed turn would send.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    agent = EchoTool()
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_channel_route(reply_texts=reply_texts_in("es", error=spanish), locale="es", target_kind="tool")),
        channel,
    )
    serve_tool(monkeypatch, agent)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    assert await store.claim_inbound("twilio", "PID1", "stranded") == "stranded"

    await redrive_module.redrive_accepted()
    await _settle()

    record = await store.get_record("stranded")
    assert record is not None
    assert record.answer_status == "error"
    # The participant sees the route's custom reply; the internal detail keeps the built-in wording.
    assert record.answer == spanish
    assert record.error is not None
    assert [n.message for n in channel.sends] == [spanish]
    assert agent.calls == []


async def test_a_stranded_turn_falls_back_to_the_default_when_the_route_lookup_fails(
    conversations_env, monkeypatch, caplog
):
    # A failed route lookup of the repaired line's wording must never make this repair path less
    # robust: it falls back to the built-in default reply.
    agent = EchoTool()
    channel = FakeChannel()
    manager = FakeManager(_channel_route(target_kind="tool"))
    _wire(monkeypatch, manager, channel)

    route = _channel_route(target_kind="tool")
    lookups = iter([RuntimeError("route store unavailable")])

    async def _fails_once(name: str):
        fault = next(lookups, None)
        if fault is not None:
            raise fault
        return route

    monkeypatch.setattr(manager, "get_route", _fails_once)
    serve_tool(monkeypatch, agent)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    assert await store.claim_inbound("twilio", "PID1", "stranded") == "stranded"

    await redrive_module.redrive_accepted()
    await _settle()

    record = await store.get_record("stranded")
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == built_in_text("error")
    assert [n.message for n in channel.sends] == [built_in_text("error")]
    assert agent.calls == []
    lookup_failures = [entry for entry in caplog.records if "could not read route" in entry.getMessage()]
    assert [(entry.levelno, type(entry.exc_info[1]) if entry.exc_info else None) for entry in lookup_failures] == [
        (logging.ERROR, RuntimeError)
    ]


async def test_two_re_drives_adopting_one_stranded_record_still_produce_one_outcome(conversations_env, monkeypatch):
    # The lease gate is not the exactly-once guard. With both workers adopting the same
    # record, the guarded complete_turn transition still admits ONE outcome and the client
    # is sent ONE message.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    _wire_tool(monkeypatch, echo)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    assert await store.claim_inbound("twilio", "PID1", "stranded") == "stranded"

    async def _both_adopt(self, message_id, now, token, lease_seconds):
        return 1

    monkeypatch.setattr(records_module.ConversationRecordStore, "claim_intake", _both_adopt)

    await asyncio.gather(redrive_module.redrive_accepted(), redrive_module.redrive_accepted())
    await _settle()

    assert [n.message for n in channel.sends] == [built_in_text("error")]
    resolved = await store.get_record("stranded")
    assert resolved is not None
    assert resolved.delivery_status is DeliveryStatus.DELIVERED


async def test_a_turn_task_that_dies_resolves_its_own_record_without_waiting_for_a_boot(conversations_env, monkeypatch):
    # The worker is still alive and has just watched its own turn task fail, so it knows
    # the turn is over: the record is given its error outcome and delivered right there,
    # not held at intake until whenever the process next restarts.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)

    async def _die(**kwargs):
        raise RuntimeError("the record store went away mid-turn")

    monkeypatch.setattr(target_module, "_resolve_turn_record", _die)
    store = _store()

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await store.get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == built_in_text("error")
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert [n.message for n in channel.sends] == [built_in_text("error")]
    # The thread's FIFO slot is given back too, so the failure costs the thread nothing.
    assert caps_module.get_turn_caps()._thread_waiters == {}


async def test_redrive_discards_an_intake_record_that_lost_its_claim(conversations_env, monkeypatch):
    # The pair is owned by another attempt, so this record is a stranded loser: it is
    # discarded, and nothing is delivered for it.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    _wire_tool(monkeypatch, echo)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "loser")
    assert await store.claim_inbound("twilio", "PID1", "winner") == "winner"

    await redrive_module.redrive_accepted()
    await _settle()

    assert await store.get_record("loser") is None
    assert channel.sends == []


async def test_redrive_isolates_a_failing_record_and_resolves_the_rest(conversations_env, monkeypatch):
    # One record raising must not abandon every other stranded record in the pass, nor abort
    # the boot handler that runs it: the failing record is left for the next pass.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()

    async def _strand(message_id: str, provider_message_id: str) -> None:
        await create_record(store, _intake_record(message_id, provider_message_id), intake_token="dead-worker")
        key = ConversationsSettings().keyspace.record_key(message_id)
        conversations_env.seed_hash(
            key, (await conversations_env.hgetall(key)) | {"intake_claim": f"dead-worker:{time.time() - 1}"}
        )

    # list_by_status orders by member, so "bad" is reached before "good".
    await _strand("bad", "PID1")
    await _strand("good", "PID2")

    real_claim = records_module.ConversationRecordStore.claim_intake

    async def _claim(self, message_id, *args, **kwargs):
        if message_id == "bad":
            raise RuntimeError("a redis blip on this one record")
        return await real_claim(self, message_id, *args, **kwargs)

    monkeypatch.setattr(records_module.ConversationRecordStore, "claim_intake", _claim)

    await redrive_module.redrive_accepted()
    await _settle()

    left = await store.get_record("bad")
    assert left is not None
    assert left.delivery_status is DeliveryStatus.ACCEPTED
    resolved = await store.get_record("good")
    assert resolved is not None
    assert resolved.answer_status == "error"
    assert resolved.delivery_status is DeliveryStatus.DELIVERED
    assert agent.calls == []


async def test_redrive_fails_a_stranded_event_record_that_owns_its_claim_without_a_line(
    conversations_env, monkeypatch, caplog
):
    # An event turn is not the participant's own, so its stranded failure is recorded and logged
    # but sends them nothing.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    store = _store()
    record = accepted_event_record("stranded-event")
    await strand_event_record(store, conversations_env, record)
    # The record owns its event claim (a crashed worker that claimed before dying).
    assert await store.claim_event("tool-line", "evt-1", "stranded-event") == "stranded-event"

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.turn"):
        await redrive_module.redrive_accepted()
        await _settle()

    resolved = await store.get_record("stranded-event")
    assert resolved is not None
    assert resolved.answer_status == "error"
    assert resolved.answer is None
    assert resolved.error == "turn was interrupted before it produced an answer"
    assert resolved.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []
    assert any(
        r.levelno == logging.ERROR and "stranded-event" in r.getMessage() and "event" in r.getMessage()
        for r in caplog.records
    )


async def test_a_redrive_that_loses_the_guard_logs_no_unvoiced_failure(conversations_env, monkeypatch, caplog):
    # The live turn resolved the record first, so the re-drive's error outcome is never stored and
    # no ERROR line may describe it.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    store = _store()
    record = accepted_event_record("raced-event")
    await strand_event_record(store, conversations_env, record)
    assert await store.claim_event("tool-line", "evt-1", "raced-event") == "raced-event"

    async def _lost_the_guard(self, completed):
        return 0

    monkeypatch.setattr(records_module.ConversationRecordStore, "complete_record", _lost_the_guard)

    with caplog.at_level(logging.WARNING, logger="tai42_skeleton.conversations.turn"):
        await redrive_module.redrive_accepted()
        await _settle()

    assert any(
        r.levelno == logging.WARNING and "raced-event" in r.getMessage() and "left intake" in r.getMessage()
        for r in caplog.records
    )
    assert not any("owes the participant no line" in r.getMessage() for r in caplog.records)
    assert channel.sends == []


async def test_redrive_discards_a_stranded_event_record_whose_claim_belongs_elsewhere(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    store = _store()
    record = accepted_event_record("loser-event")
    await strand_event_record(store, conversations_env, record)
    # Another record already owns the event claim, so the stranded one lost it.
    assert await store.claim_event("tool-line", "evt-1", "winner-event") == "winner-event"

    await redrive_module.redrive_accepted()
    await _settle()

    assert await store.get_record("loser-event") is None  # discarded, not delivered
    assert channel.sends == []


@pytest.mark.parametrize("transition", ["merge_record", "supersede_record"])
async def test_an_overlap_terminal_record_is_never_redriven_or_stranded(conversations_env, monkeypatch, transition):
    # A merged/superseded record has LEFT ``accepted``, so the intake re-drive (which adopts only
    # lapsed ``accepted`` records) never sees it as stranded, never re-runs its turn and never
    # fails it — the overlap outcome stands, and nothing is sent.
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    status = DeliveryStatus.MERGED if transition == "merge_record" else DeliveryStatus.SUPERSEDED
    accepted = await store.get_record("stranded")
    assert accepted is not None
    terminal = ConversationRecord.model_validate(
        accepted.model_dump()
        | {"delivery_status": status.value, "answer_status": None, "answer": None, "successor_id": "lead"}
    )
    assert await getattr(store, transition)(terminal) == 1

    await redrive_module.redrive_accepted()
    await _settle()

    record = await store.get_record("stranded")
    assert record is not None
    assert record.delivery_status is status
    assert record.successor_id == "lead"
    assert record.answer_status is None
    assert agent.calls == []
    assert channel.sends == []
    # Neither scan the re-drive and the delivery sweep read ever names it.
    assert (await store.list_by_status(frozenset({DeliveryStatus.ACCEPTED}))).items == []
    pass_delivery_lease(monkeypatch)
    assert [work.message_id for work in await store.pending_work(due_only=False)] == []
