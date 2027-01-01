"""The routing-row store base for the conversation bridge."""

from abc import ABC, abstractmethod
from functools import cached_property

from tai42_contract.conversations import ConversationRoute

from tai42_skeleton.conversations.ledger import ChannelSendLedger
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.mode_store import ConversationModeStore
from tai42_skeleton.conversations.pair_codes import ConversationPairCodeStore
from tai42_skeleton.conversations.persons import ConversationPersonStore
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.redeem_throttle import ConversationRedeemThrottle
from tai42_skeleton.conversations.route_ownership import RouteOwnership
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.target_config import ConversationTargetConfigStore


class DoorFlipRefusedError(Exception):
    """Raised by :meth:`BaseConversationsManager.put_route` when a door flip would strand held threads.

    The write would change the door KIND (``api`` ↔ ``channel``) of a route that already holds
    threads; a change of channel keeps the kind and is written.
    Carries what the refusing step read, so the caller's operator-facing message
    names the state the write was actually refused against and not a count read a
    round trip earlier.
    """

    def __init__(self, route_name: str, from_door: str, to_door: str, held: int) -> None:
        """Record the route, the ``from``/``to`` doors, and the held-thread count read at refusal."""
        super().__init__(f"conversation route {route_name!r} holds {held} thread(s) on its {from_door!r} door")
        self.route_name = route_name
        self.from_door = from_door
        self.to_door = to_door
        self.held = held


class BaseConversationsManager(ABC):
    """The routing-row store — keyspace 4 of the conversation bridge.

    The durable, backed-up mapping from an inbound door to the agent a turn runs and
    the runs_as key it runs AS. The in-memory backend refuses every operation with
    a loud 501.

    Also the one place every conversations store is served from: each accessor builds its
    store once per manager over the manager's ``settings``. A non-durable manager's
    accessors raise the store's own :class:`~tai42_skeleton.operations.errors.NotSupportedError`
    on every read (a refusal is never cached).
    """

    def __init__(self, settings: ConversationsSettings) -> None:
        """Store the conversations ``settings`` on the manager."""
        self.settings = settings

    @property
    @abstractmethod
    def durable(self) -> bool:
        """Whether this backend persists conversation state, so the stores can be served."""
        ...

    @cached_property
    def records(self) -> ConversationRecordStore:
        """The answer/record store."""
        return ConversationRecordStore(self.settings, self)

    @cached_property
    def persons(self) -> ConversationPersonStore:
        """The person store."""
        return ConversationPersonStore(self.settings)

    @cached_property
    def modes(self) -> ConversationModeStore:
        """The per-thread mode-override store."""
        return ConversationModeStore(self.settings, self)

    @cached_property
    def pair_codes(self) -> ConversationPairCodeStore:
        """The pairing-code store."""
        return ConversationPairCodeStore(self.settings)

    @cached_property
    def target_configs(self) -> ConversationTargetConfigStore:
        """The per-target conversation config store."""
        return ConversationTargetConfigStore(self.settings)

    @cached_property
    def redeem_throttle(self) -> ConversationRedeemThrottle:
        """The pairing-code redeem throttle."""
        return ConversationRedeemThrottle(self.settings)

    @cached_property
    def media_meta(self) -> InboundMediaMetaStore:
        """The inbound-media metadata store."""
        return InboundMediaMetaStore(self.settings)

    @cached_property
    def send_ledger(self) -> ChannelSendLedger:
        """The channel send ledger."""
        return ChannelSendLedger(self.settings)

    @abstractmethod
    async def put_route(self, route: ConversationRoute) -> bool:
        """Store ``route`` (an upsert — create or replace), keeping the name index in lockstep.

        Return ``True`` when the row is newly created, ``False`` when it replaced an
        existing row of the same name. A newly created row holds no thread: what an earlier
        route of the name left in its thread indexes is dropped before the row is written.

        Raise :class:`DoorFlipRefusedError` — writing nothing — when the row already stored
        under that name carries a door of a DIFFERENT KIND (``api`` ↔ ``channel``) and the
        route's thread index is not empty; a change of channel keeps the kind and is written.
        The stored door kind, the thread count and the write are ONE step: the two kinds key
        their threads differently, so a flip that landed while a first message was opening a
        thread would lock that thread's owner out of a transcript they own, and the revert
        would then be refused too.
        """
        ...

    @abstractmethod
    async def rewrite_route(self, route: ConversationRoute) -> bool:
        """Replace the stored row ``route`` names with ``route``, its door unchanged; ``False`` when none is stored.

        The write of a route with its ownership fields or its conversion lines alone rewritten, so it
        takes none of the route write service's rules and never stores a route a delete removed.
        """
        ...

    @abstractmethod
    async def get_route(self, route_name: str) -> ConversationRoute | None:
        """The stored row for ``route_name``, or ``None`` when no such route exists.

        Its ``callback_secret`` is included, for the delivery executor.
        """
        ...

    @abstractmethod
    async def route_ownership(self, route_name: str) -> RouteOwnership | None:
        """The ownership fields of the stored row for ``route_name``, or ``None`` when no such route exists.

        A row whose definition cannot be read answers them all the same; one whose ownership
        fields cannot be read raises.
        """
        ...

    @abstractmethod
    async def delete_route(self, route_name: str) -> bool:
        """Remove the row for ``route_name``, keeping the name index in lockstep.

        Return ``True`` when a row was removed, ``False`` when none existed.
        """
        ...

    @abstractmethod
    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        """Every stored routing row keyed by route name, with a count of unreadable ones.

        Each ``callback_secret`` is included, for internal consumers. The second element counts
        the indexed names whose row was gone or unparseable, so a shorter map is a truthful
        count and never a silent cut.
        """
        ...
