"""The shared world of the absorbed-person erase tests: persons on one multichannel target, their
conversations, their parks and state, a link between two of them, and a scan of every store.

The conversations stores run the real script text on ``fakeredis[lua]``; the states service is the
real one over the in-memory fake Postgres; the interactions store is its fake Redis; the checkpoint
provider records every thread it was asked to forget. A link is the redeem's store steps: the merge,
then the re-key of the absorbed person's parks onto the survivor.
"""

from __future__ import annotations

import asyncio
import importlib
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelAddress, ChannelDeliveryError, ChannelNotification, SendOutcome
from tai42_contract.conversations import AnswerPart, ConversationRoute, Person, PersonAddress, TargetConversationConfig
from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import instance
from tai42_skeleton.app.facets import StatesFacet
from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.conversations.caps import TurnCaps
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.persons import PairingTarget, _address_key_of
from tai42_skeleton.conversations.send_models import AskSend
from tai42_skeleton.conversations.sends import SendAttempts, recorded_send
from tai42_skeleton.conversations.thread_ids import (
    RouteThreadId,
    parse_thread_id,
    person_thread_id,
    route_thread_id,
)
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.interactions.helper import rekey_park_subjects
from tai42_skeleton.runs.chokepoint import delivery_fire
from tai42_skeleton.states.outbox import enqueue as enqueue_module
from tai42_skeleton.states.service import StatesService

from ..states.conftest import FakeStatesPg, serve_states_store_to_any_client
from ..states.fake_service_store import _FakeStorage
from .conftest import (
    DeclaresNoRunKind,
    FakeChannel,
    LuaEnv,
    RecordingSaver,
    _api_route,
    _channel_route,
    create_record,
    install_send_channel,
)
from .route_thread_writes import writers

# The package re-exports the ``operator_send`` function under the module's own name.
_operator_send_module = importlib.import_module("tai42_skeleton.conversations.turn.operator_send")

STATE = "assistant_memory"
TARGET = PairingTarget(target_kind="agent", target_name="echo")
_TARGET_KEY = (TARGET.target_kind, TARGET.target_name)
LINE_IDENTITY = "+15550001111"
LINE_B_IDENTITY = "+15550009999"
LINE = _channel_route("line", LINE_IDENTITY)
LINE_B = _channel_route("line-b", LINE_B_IDENTITY)
CHAT = _api_route("chat")
CHAT_2 = _api_route("chat-2")

# The persons of the erase cases, each with the addresses it holds.
P, Q, M, R, S = "p0000001", "q0000001", "m0000001", "r0000001", "s0000001"
X, Y, Z = "x0000001", "y0000001", "z0000001"
P1, P2 = "+15550001001", "+15550001002"
Q1, Q2 = "+15550002001", "+15550002002"
M1, M2 = "+15550005001", "+15550005002"
R1, R2 = "+15550006001", "+15550006002"
S1, S2 = "+15550008001", "+15550008002"
Y1 = "+15550004001"
Z1 = "+15550009001"
#: A second identity ``line`` answers from once it is rewritten in place.
I2 = "+15550003333"
LINE_I2 = LINE.model_copy(update={"our_identity": I2})


def channel_address(route: ConversationRoute, address: str) -> PersonAddress:
    """``address`` on the channel route ``route``, as the person store keeps it."""
    return PersonAddress(
        door=route.door,
        routes=[route.route_name],
        our_identity=route.our_identity,
        address=address,
        linked_at=datetime.now(UTC),
    )


def api_address(address: str, *routes: ConversationRoute) -> PersonAddress:
    """The api ``address`` that wrote under ``routes``."""
    return PersonAddress(
        door="api:conversations-messages",
        routes=[route.route_name for route in routes],
        our_identity=None,
        address=address,
        linked_at=datetime.now(UTC),
    )


def person(person_id: str, *addresses: PersonAddress, age_days: int = 0) -> Person:
    """A person of the target with ``addresses``, created ``age_days`` days ago."""
    return Person(
        person_id=person_id,
        target_kind=TARGET.target_kind,
        target_name=TARGET.target_name,
        created_at=datetime.now(UTC) - timedelta(days=age_days),
        addresses=list(addresses),
    )


def state_row(kind: str, key: str) -> tuple[str, str, str, str, str]:
    """The states store key of the target's declared state on the subject ``(kind, key)``."""
    return (STATE, *_TARGET_KEY, kind, key)


def _park_request(store: Any, interaction_id: str, person_id: str | None):
    from tai42_contract.interactions import AnswerFormat, InteractionRequest
    from tai42_contract.states import StateContext, SubjectCandidates

    now = datetime.now(UTC)
    expiry = now + timedelta(hours=1)
    context = None
    if person_id is not None:
        candidates = SubjectCandidates(
            target_kind=TARGET.target_kind, target_name=TARGET.target_name, by_kind={"person": person_id}
        )
        context = StateContext(door="api:conversations-messages", candidates=candidates, thread=None)
    return InteractionRequest(
        interaction_id=interaction_id,
        group_id=f"g-{interaction_id}",
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(interaction_id),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        continuation_state_context=context,
        expiry_at=expiry,
    )


@dataclass
class HeldSend:
    """A recorded ``notify`` send held inside its medium call until the test answers it."""

    message_id: str
    task: asyncio.Future[Any]
    medium: asyncio.Future[SendOutcome]

    async def answer(self, address: str, our_identity: str) -> None:
        """The medium accepts the send for ``address`` from ``our_identity``."""
        self.medium.set_result(SendOutcome(our_identity=our_identity, address=address, message_ids=["held-1"]))
        await self.task

    async def fail(self) -> None:
        """The medium refuses the send; the send's error reaches its caller."""
        self.medium.set_exception(ChannelDeliveryError("the medium refused the send", retryable=False))
        try:
            await self.task
        except ChannelDeliveryError:
            return
        raise AssertionError("a refused send raised nothing")

    async def time_out(self) -> None:
        """The medium never answers; the send passes its bound and its outcome is unknown."""
        try:
            await self.task
        except ChannelDeliveryError:
            return
        raise AssertionError("a send past its bound raised nothing")


@dataclass
class World:
    """Every store a person erase reaches, and the handles a test seeds them through."""

    lua_env: LuaEnv
    states_pg: FakeStatesPg
    parks: tuple[Any, Any]
    saver: RecordingSaver
    channel: FakeChannel = field(default_factory=FakeChannel)
    _clock: float = field(default_factory=time.time)

    @property
    def settings(self):
        return self.lua_env.store.settings

    @property
    def redis(self):
        return self.lua_env.redis

    @property
    def persons(self):
        return self.lua_env.manager.persons

    async def routes(self, *routes: ConversationRoute) -> None:
        """Store ``routes`` and make the target multichannel."""
        for route in routes:
            await self.lua_env.manager.put_route(route)
        await self.lua_env.manager.target_configs.upsert(
            TargetConversationConfig(target_kind=TARGET.target_kind, target_name=TARGET.target_name, multichannel=True)
        )

    async def seed(self, who: Person, *, state: bool = True) -> Person:
        """Plant ``who``'s row and index fields, with a ``person``-subject state unless ``state`` is false."""
        await self.lua_env.seed_person(who)
        if state:
            self.states_pg.seed_record(STATE, *_TARGET_KEY, "person", who.person_id, {"n": 1})
        return who

    def thread_state(self, thread_id: str) -> None:
        """A ``thread``-subject state on ``thread_id``."""
        self.states_pg.seed_record(STATE, *_TARGET_KEY, "thread", thread_id, {"n": 1})

    async def record(
        self, message_id: str, route: ConversationRoute, thread_id: str, address: str, **update: Any
    ) -> str:
        """An answered inbound with its reply in ``thread_id`` from ``address``, created as the door does."""
        self._clock += 1
        record = ConversationRecord(
            message_id=message_id,
            route_name=route.route_name,
            door=route.door,
            thread_id=thread_id,
            client_address=address,
            our_identity=route.our_identity,
            origin="client",
            inbound_text="hi",
            answer_status="answered",
            answer="ok",
            delivery_status=DeliveryStatus.DELIVERED,
            created_at=self._clock,
            updated_at=self._clock,
        )
        return await create_record(self.lua_env.store, record.model_copy(update=update), route=route)

    def install_channel(self, monkeypatch, channel: FakeChannel | None = None) -> FakeChannel:
        """Answer every ``notify_user`` channel lookup with ``channel`` (the world's own by default)."""
        return install_send_channel(monkeypatch, channel if channel is not None else self.channel)

    async def notify(self, address: str) -> str:
        """A ``notify_user`` send to the twilio ``address``; answers the send record's id."""
        before = await self.record_ids()
        await notify_user(ChannelNotification(message="hello", recipient=address), channel="twilio")
        [message_id] = await self.record_ids() - before
        return message_id

    async def ask(self, address: str, interaction_id: str, our_identity: str = "+15550001111") -> str:
        """An ``ask`` send record to the twilio ``address`` that the medium delivered; answers its id."""
        before = await self.record_ids()
        attempts = SendAttempts()

        async def _send() -> SendOutcome:
            attempts.start()
            return SendOutcome(our_identity=our_identity, address=address, message_ids=[f"ask-{interaction_id}"])

        await recorded_send(
            channel="twilio",
            channel_obj=self.channel,  # pyright: ignore[reportArgumentType]
            address=ChannelAddress(our_identity=our_identity, address=address),
            parts=[AnswerPart(message="proceed?")],
            sent_by="ask",
            send=_send,
            bound=30.0,
            ask=AskSend(interaction_id=interaction_id, answer_format="text", sensitive=False),
            attempts=attempts,
        )
        [message_id] = await self.record_ids() - before
        return message_id

    async def held_send(self, address: str, our_identity: str = "+15550001111", *, bound: float = 30.0) -> HeldSend:
        """Begin a ``notify`` send to the twilio ``address`` and hold it inside its medium call."""
        before = await self.record_ids()
        medium: asyncio.Future[SendOutcome] = asyncio.get_running_loop().create_future()
        entered = asyncio.Event()

        async def _send() -> SendOutcome:
            entered.set()
            return await medium

        task = asyncio.ensure_future(
            recorded_send(
                channel="twilio",
                channel_obj=self.channel,  # pyright: ignore[reportArgumentType]
                address=ChannelAddress(our_identity=our_identity, address=address),
                parts=[AnswerPart(message="hello")],
                sent_by="notify",
                send=_send,
                bound=bound,
            )
        )
        await asyncio.wait_for(entered.wait(), WAIT_TIMEOUT_S)
        [message_id] = await self.record_ids() - before
        return HeldSend(message_id=message_id, task=task, medium=medium)

    async def park(self, interaction_id: str, thread_id: str, person_id: str | None = None) -> None:
        """An async park bound to ``thread_id``, and to the ``person`` subject ``person_id`` when given."""
        store, fake = self.parks
        await store.add(
            fake,
            _park_request(store, interaction_id, person_id),
            idle_ttl=86400,
            continuation_fingerprint="fp-1",
            thread_id=thread_id,
        )

    async def park_stands(self, interaction_id: str) -> bool:
        store, fake = self.parks
        return await store.get_state(fake, interaction_id) is not None

    async def link(self, person_id_a: str, person_id_b: str) -> Person:
        """The redeem's store steps: the merge, then the re-key of the absorbed person's parks."""
        survivor = await self.persons.merge(person_id_a, person_id_b)
        for absorbed_id in {person_id_a, person_id_b} - {survivor.person_id}:
            await rekey_park_subjects(
                [
                    ("person", absorbed_id, survivor.person_id),
                    ("thread", person_thread_id(absorbed_id), person_thread_id(survivor.person_id)),
                ]
            )
        return survivor

    async def record_ids(self) -> set[str]:
        prefix = self.settings.keyspace.record_key("")
        return {key.removeprefix(prefix) async for key in self.redis.scan_iter(match=f"{prefix}*")}

    async def dump(self) -> dict[str, Any]:
        """Every conversations key with its whole value."""
        out: dict[str, Any] = {}
        async for key in self.redis.scan_iter(match="*"):
            kind = await self.redis.type(key)
            if kind == "string":
                out[key] = await self.redis.get(key)
            elif kind == "hash":
                out[key] = await self.redis.hgetall(key)
            elif kind == "set":
                out[key] = sorted(await self.redis.smembers(key))
            elif kind == "zset":
                out[key] = await self.redis.zrange(key, 0, -1)
            elif kind == "list":
                out[key] = await self.redis.lrange(key, 0, -1)
            else:
                out[key] = kind
        return out

    async def naming(self, *tokens: str) -> dict[str, Any]:
        """Every conversations key whose name or value carries one of ``tokens``.

        An inbound-dedupe marker under its TTL outlives an erase by design and is left out: a
        provider redelivery must not re-enter the message."""
        dedupe = self.settings.keyspace.dedupe_key("channel", "id").removesuffix("channel:id")
        found = {}
        for key, value in (await self.dump()).items():
            if not any(t in f"{key} {value}" for t in tokens):
                continue
            if key.startswith(dedupe) and await self.redis.ttl(key) > 0:
                continue
            found[key] = value
        return found

    def states_naming(self, *keys: str) -> list[tuple[str, ...]]:
        """Every states row whose subject key is one of ``keys``."""
        return [row for row in self.states_pg.records if row[4] in keys]

    def interaction_keys_naming(self, *tokens: str) -> list[str]:
        """Every park index set of the interactions store whose name or members carry one of ``tokens``.

        A set with no members is absent, as Redis drops a set when its last member goes. The
        ``subject-scopes`` index is coarse by design: it holds only scope names and may name a scope
        whose parks set is drained, so the parks sets it points at are what is scanned."""
        _store, fake = self.parks
        return [
            f"{key} {sorted(members)}"
            for key, members in fake._sets.items()
            if members and "parks" in key and any(t in f"{key} {sorted(members)}" for t in tokens)
        ]

    def index_field(self, address: PersonAddress) -> str:
        return _address_key_of(address)

    async def index(self) -> dict[str, str]:
        return await self.redis.hgetall(self.settings.keyspace.person_index_key(*_TARGET_KEY))


async def leftovers(
    world: World,
    *tokens: str,
    threads: tuple[str, ...] = (),
    parks: tuple[str, ...] = (),
    standing: tuple[str, ...] = (),
) -> dict[str, Any]:
    """What still names ``tokens`` or ``threads``: conversations keys, park index keys, states rows,
    standing parks, and threads whose checkpoint was not forgotten.

    ``standing`` are message ids whose records stand elsewhere by design; their rows and the keys
    naming them are not counted."""
    every = (*tokens, *threads)
    keys = {
        key: value
        for key, value in (await world.naming(*every)).items()
        if not any(message_id in f"{key} {value}" for message_id in standing)
    }
    found: dict[str, Any] = {
        "keys": keys,
        "park_index": world.interaction_keys_naming(*every),
        "states": world.states_naming(*tokens, *threads, *(person_thread_id(t) for t in tokens)),
        "parks": [interaction_id for interaction_id in parks if await world.park_stands(interaction_id)],
        "checkpoints": [thread for thread in threads if thread not in world.saver.deleted],
    }
    return {name: value for name, value in found.items() if value}


async def assert_clean(
    world: World,
    *tokens: str,
    threads: tuple[str, ...] = (),
    parks: tuple[str, ...] = (),
    standing: tuple[str, ...] = (),
) -> None:
    """Nothing in any store names ``tokens`` or ``threads``, each park is gone and each checkpoint forgotten."""
    found = await leftovers(world, *tokens, threads=threads, parks=parks, standing=standing)
    assert found == {}, found


@pytest.fixture
def states_pg(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeStatesPg]:
    """The states store on an in-memory fake Postgres, configured, behind a bound app's ``states`` facet."""
    fake = FakeStatesPg()
    serve_states_store_to_any_client(monkeypatch, fake)

    async def _no_dispatch(service, row_id, *, has_records, has_calls):
        return None

    monkeypatch.setattr(enqueue_module, "dispatch_pending_save", _no_dispatch)
    app = SimpleNamespace(_states_service=StatesService(), storage=_FakeStorage(), tools=DeclaresNoRunKind())
    app.states = StatesFacet(app)  # pyright: ignore[reportArgumentType]
    monkeypatch.setattr(instance, "_app", app)
    fake.seed_declaration(STATE, subject_kinds=["thread", "person"])
    with tai42_app.bound(app):
        yield fake


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> list[ConversationRecord]:
    """The intakes a door scheduled a turn for; no turn runs."""
    seen: list[ConversationRecord] = []

    async def _schedule(caps, *, intake, **kwargs):
        seen.append(intake)
        caps.release_thread_slot(intake.thread_id)

    for module in (intake_module, api_door_module, event_door_module):
        monkeypatch.setattr(module, "_schedule_turn", _schedule)
    return seen


@pytest.fixture
async def world(
    lua_env: LuaEnv,
    states_pg: FakeStatesPg,
    interactions_parks: Any,
    sink_redis: Any,
    checkpoint_saver: RecordingSaver,
    monkeypatch: pytest.MonkeyPatch,
) -> World:
    """The world on the package's stores, its channel answering every ``notify_user`` lookup."""
    world = World(lua_env=lua_env, states_pg=states_pg, parks=interactions_parks, saver=checkpoint_saver)
    world.install_channel(monkeypatch)
    return world


async def thread_writers(world: World, thread: str) -> set[str]:
    """The writers of the records standing in ``thread``."""
    return await writers(world.lua_env, thread)


async def writer_threads(world: World, writer: str) -> set[str]:
    """The threads on ``writer``'s visit list."""
    return await world.redis.smembers(world.settings.keyspace.writer_threads_key(writer))


async def standing_records(world: World, message_ids: list[str]) -> list[str]:
    """The ids of ``message_ids`` whose record still stands."""
    return [message_id for message_id in message_ids if await world.lua_env.store.get_record(message_id) is not None]


async def absorbed_into_pointer(world: World, person_id: str) -> str | None:
    """The person ``person_id``'s absorbed-into pointer names, if any."""
    return await world.redis.get(world.settings.keyspace.person_absorbed_into_key(person_id))


def person_parks(*person_ids: str) -> tuple[str, ...]:
    """The thread and person parks ``two_address_person`` makes for each person."""
    return tuple(f"{person_id}-park-{kind}" for person_id in person_ids for kind in ("thread", "person"))


def person_threads(*person_ids: str) -> tuple[str, ...]:
    """The person thread of each person."""
    return tuple(person_thread_id(person_id) for person_id in person_ids)


def absorbed_into_refusal(person_id: str, survivor: str) -> str:
    """The refusal an erase of ``person_id``, absorbed into ``survivor``, answers."""
    return (
        f"conversation person {person_id!r} was absorbed into person {survivor!r} by a link and is not erased on "
        f"its own: erase {survivor!r}, which clears {survivor!r} and every person it absorbed, {person_id!r} included"
    )


async def two_address_person(world: World, person_id: str, first: str, second: str, *, age_days: int) -> list[str]:
    """A person with an address on ``line`` and one on ``line-b``, its conversation in its person thread.

    An inbound on each route, a ``notify_user`` send and an ``ask``, a park on its thread and one on
    its ``person`` subject, and a ``thread``-subject state. Answers the message ids.
    """
    await world.seed(
        person(person_id, channel_address(LINE, first), channel_address(LINE_B, second), age_days=age_days)
    )
    thread = person_thread_id(person_id)
    ids = [
        await world.record(f"{person_id}-in-1", LINE, thread, first),
        await world.record(f"{person_id}-in-2", LINE_B, thread, second),
        await world.notify(first),
        await world.ask(second, f"{person_id}-ask", our_identity=LINE_B_IDENTITY),
    ]
    await world.park(f"{person_id}-park-thread", thread)
    await world.park(f"{person_id}-park-person", thread, person_id=person_id)
    world.thread_state(thread)
    return ids


async def single_address_person(world: World, person_id: str, address: str) -> tuple[str, list[str]]:
    """A person with one address on ``line``, its conversation in ``bridge:line:{address}``.

    An inbound, a ``notify_user`` send, an ``ask``, a park on the thread, a mode override and a
    ``thread``-subject state. Answers the thread and the message ids.
    """
    await world.seed(person(person_id, channel_address(LINE, address)))
    thread = route_thread_id(LINE.route_name, address)
    ids = [
        await world.record(f"{person_id}-in-1", LINE, thread, address),
        await world.notify(address),
        await world.ask(address, f"{person_id}-ask"),
    ]
    await world.park(f"{person_id}-park-thread", thread)
    await world.lua_env.manager.modes.set_mode(thread, "manual")
    world.thread_state(thread)
    return thread, ids


async def q_chat_on_line(world: World) -> tuple[str, str]:
    """``Q`` with its address ``Q1`` on ``line`` and one inbound there; answers the thread and the record id."""
    await world.seed(person(Q, channel_address(LINE, Q1)))
    thread = route_thread_id(LINE.route_name, Q1)
    return thread, await world.record(f"{Q}-in-1", LINE, thread, Q1)


async def held_operator_send(
    world: World, monkeypatch: pytest.MonkeyPatch, route: ConversationRoute, address: str
) -> str:
    """An operator's message into ``bridge:{route}:{address}``, its delivery held; answers its id.

    The erase forgets the thread's checkpoint either way."""
    monkeypatch.setattr(_operator_send_module, "spawn_delivery", lambda message_id: None)
    return await _operator_send_module.operator_send(
        route=route,
        thread_id=route_thread_id(route.route_name, address),
        client_address=address,
        text="on it",
        operator_principal="operator-1",
    )


async def answer_newest_turn(world: World, scheduled: list[ConversationRecord]) -> str:
    """The newest scheduled turn answered, so it leaves intake; answers its id."""
    intake = scheduled[-1]
    answered = intake.model_copy(
        update={"answer_status": "answered", "answer": "ok", "delivery_status": DeliveryStatus.PENDING_DELIVERY}
    )
    assert await world.lua_env.store.complete_turn(answered) == 1
    return intake.message_id


async def complete_parked_turn(world: World, monkeypatch: pytest.MonkeyPatch, thread: str, completion_id: str) -> str:
    """The completion of the turn parked in the route thread ``thread``, its delivery held; answers its record id."""
    parked = parse_thread_id(thread)
    assert isinstance(parked, RouteThreadId)
    monkeypatch.setattr(completion_delivery_module, "spawn_delivery", lambda message_id: None)
    with delivery_fire(completion_id):
        out = await completion_delivery_module.deliver_tool_completion(
            thread_id=thread,
            route_name=parked.route_name,
            client_address=parked.client_address,
            inbound_kind="message",
            target_name=TARGET.target_name,
            result="done",
            completion_id=completion_id,
            status=PARK_COMPLETION_SUCCEEDED,
        )
    assert out == {"message_id": completion_id}
    return completion_id


def look_under_the_hold(thread: str) -> Callable[[str, object], bool]:
    """A pause predicate on the persons' ``outside_writer`` that holds at the look at ``thread``
    under its hold: the early check looks at it, then the erase before its hold, then under it."""
    looks: list[str] = []

    def _when(looked: str, _erased: object) -> bool:
        looks.extend([looked] if looked == thread else [])
        return looked == thread and len(looks) == 3

    return _when


def record_thread_reservations(monkeypatch: pytest.MonkeyPatch, caps: TurnCaps) -> list[str]:
    """Each thread ``caps`` reserves a slot for, in order; the reservation still runs."""
    reserved: list[str] = []
    real_reserve = caps.reserve_thread_slot

    def _reserve_spy(thread_id: str) -> None:
        reserved.append(thread_id)
        real_reserve(thread_id)

    monkeypatch.setattr(caps, "reserve_thread_slot", _reserve_spy)
    return reserved


__all__ = [
    "CHAT",
    "CHAT_2",
    "I2",
    "LINE",
    "LINE_B",
    "LINE_B_IDENTITY",
    "LINE_I2",
    "LINE_IDENTITY",
    "M1",
    "M2",
    "P1",
    "P2",
    "Q1",
    "Q2",
    "R1",
    "R2",
    "S1",
    "S2",
    "STATE",
    "TARGET",
    "Y1",
    "Z1",
    "HeldSend",
    "M",
    "P",
    "Q",
    "R",
    "S",
    "World",
    "X",
    "Y",
    "Z",
    "absorbed_into_pointer",
    "absorbed_into_refusal",
    "answer_newest_turn",
    "api_address",
    "assert_clean",
    "channel_address",
    "complete_parked_turn",
    "held_operator_send",
    "leftovers",
    "look_under_the_hold",
    "person",
    "person_parks",
    "person_thread_id",
    "person_threads",
    "q_chat_on_line",
    "record_thread_reservations",
    "route_thread_id",
    "scheduled",
    "single_address_person",
    "standing_records",
    "state_row",
    "states_pg",
    "thread_writers",
    "two_address_person",
    "world",
    "writer_threads",
]
