"""The conversation-delivery machine driven against a faked record store and send ledger."""

from __future__ import annotations

import asyncio
import inspect
import time
import types
from typing import TYPE_CHECKING

import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelInputError, SendOutcome
from tai42_kit.clients.testing import client_ctx_yielding
from tests._fakes.addressing_channels import AddressingChannel

from tai42_skeleton.conversations import delivery_tasks as delivery_tasks_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import record_index as record_index_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.settings import ConversationsSettings

from .._fakes.conversation_delivery import confirm_deliveries_by
from .conftest import serve_record_store_client
from .fake_record_redis import FakeRecordRedis

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tai42_contract.conversations import AnswerPart

    from tai42_skeleton.conversations.records import ConversationRecordStore

CHUNK_CHARS = 10


class WorkerDiedError(RuntimeError):
    """What a channel raises to stand in for the worker vanishing mid-send — not a
    ``ChannelDeliveryError``, so the executor does not turn it into a ``failed`` record."""


@pytest.fixture
def delivery_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The conversations store, a two-minute delivery lease and a ``CHUNK_CHARS`` split for the channel."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_CLAIM_LEASE_SECONDS", "120")
    monkeypatch.setenv("CONVERSATIONS_MAX_MESSAGE_CHARS", f'{{"twilio": {CHUNK_CHARS}}}')


@pytest.fixture
def delivery_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRecordRedis:
    """One faked redis behind both the record store and the send ledger, so a test reads
    the same keyspace the executor writes through."""
    backing = FakeRecordRedis()
    serve_record_store_client(monkeypatch, client_ctx_yielding(backing))
    monkeypatch.setattr(ledger_module, "client_ctx", client_ctx_yielding(backing))
    return backing


@pytest.fixture
def no_grace_timers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hour-long fallback confirmation a completed channel send schedules is a
    different mechanism; stubbing it keeps these tests to the send itself."""

    async def _noop(message_id: str, grace_seconds: float) -> None:
        return None

    confirm_deliveries_by(monkeypatch, _noop)


@pytest.fixture
def leftover_deliveries_cancelled() -> Iterator[None]:
    """After the test, cancel every delivery task it left running."""
    yield
    for task in list(delivery_tasks_module._DELIVERY_TASKS):
        task.cancel()
    delivery_tasks_module._DELIVERY_TASKS.clear()


class ScriptedSendChannel(AddressingChannel):
    """Records every chunk it is asked to send. ``crash_on`` abandons the send on the nth
    chunk (a dead worker), ``fail_on`` refuses it the way a provider does with a NON-retryable
    ``ChannelDeliveryError`` (a vendor validation rejection / hard 4xx), ``retryable_fail_on``
    raises a RETRYABLE ``ChannelDeliveryError`` (a transport fault), ``input_fail_on`` permanently
    refuses its shape (a ``ChannelInputError``), and ``hang_on`` never returns from it (a send
    still in flight)."""

    def __init__(
        self,
        prefix: str = "out",
        *,
        crash_on: int | None = None,
        fail_on: int | None = None,
        retryable_fail_on: int | None = None,
        input_fail_on: int | None = None,
        hang_on: int | None = None,
        watch=None,
    ) -> None:
        self.sends: list[str] = []
        self._prefix = prefix
        self._crash_on = crash_on
        self._fail_on = fail_on
        self._retryable_fail_on = retryable_fail_on
        self._input_fail_on = input_fail_on
        self._hang_on = hang_on
        self._watch = watch

    async def notify(self, notification) -> SendOutcome:
        self.sends.append(notification.message)
        if self._watch is not None:
            watched = self._watch()
            if inspect.isawaitable(watched):
                await watched
        if self._crash_on is not None and len(self.sends) == self._crash_on:
            raise WorkerDiedError("the worker died mid-send")
        if self._fail_on is not None and len(self.sends) == self._fail_on:
            raise ChannelDeliveryError("the provider refused the chunk")
        if self._retryable_fail_on is not None and len(self.sends) == self._retryable_fail_on:
            raise ChannelDeliveryError("the medium had a transient fault", retryable=True)
        if self._input_fail_on is not None and len(self.sends) == self._input_fail_on:
            raise ChannelInputError("the provider cannot render the chunk")
        if self._hang_on is not None and len(self.sends) == self._hang_on:
            await asyncio.Event().wait()
        return self.outcome(notification, [f"{self._prefix}-{len(self.sends)}"])


def answered_channel_record(
    message_id: str, answer: str, *, answer_parts: list[AnswerPart] | None = None
) -> ConversationRecord:
    """A record a channel client asked on ``line``, answered and not yet delivered."""
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id=f"bridge:line:{message_id}",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text=f"ask {message_id}",
        answer_status="answered",
        answer=answer,
        answer_parts=answer_parts,
        created_at=now,
        updated_at=now,
    )


def answered_parts_record(message_id: str, parts: list[AnswerPart]) -> ConversationRecord:
    """A channel record carrying an ordered multi-message/rich answer — ``answer`` is the
    NON-BLANK part messages joined (a media-only part contributes nothing), ``answer_parts`` the
    parts the delivery machine sends one at a time."""
    answer = "\n\n".join(part.message for part in parts if part.message.strip())
    return answered_channel_record(message_id, answer, answer_parts=parts)


def delivery_claim(fake: FakeRecordRedis, message_id: str) -> tuple[str, float]:
    """The record's live lease as ``(token, expiry)``; an empty token when it is free."""
    raw = fake._hashes[ConversationsSettings().keyspace.record_key(message_id)]["claim"]
    if not raw:
        return "", 0.0
    token, expiry = raw.split(":", 1)
    return token, float(expiry)


def expire_delivery_claim(fake: FakeRecordRedis, message_id: str) -> None:
    """Age the record's lease out — what the passage of time does to a dead worker's."""
    key = ConversationsSettings().keyspace.record_key(message_id)
    token = fake._hashes[key]["claim"].split(":", 1)[0]
    fake._hashes[key]["claim"] = f"{token}:{time.time() - 1}"


def pass_delivery_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """From here the delivery passes list as if one delivery lease had gone by since every record was minted."""
    ahead = ConversationsSettings().delivery_claim_lease_seconds + 1
    monkeypatch.setattr(record_index_module, "time", types.SimpleNamespace(time=lambda: time.time() + ahead))


def forget_record_before(monkeypatch: pytest.MonkeyPatch, message_id: str, step: str) -> None:
    """Forget ``message_id`` right before the record store's ``step`` runs."""
    owner = records_module.ConversationRecordStore
    real = getattr(owner, step)

    async def forgotten_first(self, *args, **kwargs):
        assert await self.delete_record(await stored_record(self, message_id))
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(owner, step, forgotten_first)


async def stored_record(store: ConversationRecordStore, message_id: str) -> ConversationRecord:
    """The stored record of ``message_id``, which must exist."""
    record = await store.get_record(message_id)
    assert record is not None
    return record


async def drain_spawned_deliveries() -> None:
    """Await every delivery task still running."""
    pending = [task for task in delivery_tasks_module._DELIVERY_TASKS if not task.done()]
    if pending:
        await asyncio.gather(*pending)
