"""The checkpoint provider registry: each store registers its facts and the hooks the kit applies its features through.

A store is a :class:`CheckpointProvider` subclass registered with :func:`register_checkpoint_provider`
at its module's import; ``LLM_PROVIDER_CHECKPOINT`` (or a run's own ``checkpoint_provider``) names
the registration a saver is built from. The kit reads a store's three facts and nothing else about it:
whether a parked run survives a restart, how expired threads leave the store, and how its saver stores
a channel value. :func:`shared_value_threshold` is the one place the store's facts and the deployment's
``LLM_PROVIDER_CHECKPOINT_SHARED_VALUES`` meet.

The registry is plain module state, filled at import. Registering the same class again (a module
re-executed by a reload) changes nothing; a removed registering module keeps its registration until
the process restarts.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, cast, get_args

from tai42_contract.app import tai42_app

from tai42_kit.llm.settings import LLMProviderSettings, llm_provider_settings
from tai42_kit.registry.staged import NamedFactoryRegistry
from tai42_kit.settings import TaiBaseSettings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import BaseCheckpointSaver, ChannelVersions, Checkpoint
    from pydantic_settings import BaseSettings

    from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource, _GuardedSerializer
    from tai42_kit.llm.checkpoint.chunking import ValueChunker, ValueEncoding
    from tai42_kit.llm.checkpoint.envelope import CheckpointCodec
    from tai42_kit.llm.checkpoint.retention import ThreadRetention
    from tai42_kit.llm.checkpoint.value_store import CheckpointValueStore

RetentionMode = Literal["native_ttl", "sweep", "process"]
ChannelStorage = Literal["per_checkpoint", "per_version"]

_NAME_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_-]*$")


class UnknownCheckpointProviderError(ValueError):
    """A checkpoint provider name no registration holds."""


@dataclass(frozen=True)
class CheckpointProviderFacts:
    """What the kit reads about one checkpoint store."""

    # A parked run survives a process restart.
    durable: bool
    # How expired threads leave the store: the saver's own key TTL, the platform sweep,
    # or the end of the process that holds them.
    retention: RetentionMode
    # How the saver stores a channel value: copied into every checkpoint that carries it,
    # or once per version of the channel.
    channel_storage: ChannelStorage

    def __post_init__(self) -> None:
        """Refuse a value outside its kind, and a durable store whose threads end with the process."""
        if type(self.durable) is not bool:
            raise ValueError(f"checkpoint provider fact durable must be a bool, got {self.durable!r}")
        if self.retention not in get_args(RetentionMode):
            raise ValueError(
                f"checkpoint provider fact retention must be one of {', '.join(get_args(RetentionMode))}, "
                f"got {self.retention!r}"
            )
        if self.channel_storage not in get_args(ChannelStorage):
            raise ValueError(
                f"checkpoint provider fact channel_storage must be one of {', '.join(get_args(ChannelStorage))}, "
                f"got {self.channel_storage!r}"
            )
        if self.durable and self.retention == "process":
            raise ValueError("a checkpoint store whose threads end with the process is not durable")


@dataclass(frozen=True)
class CheckpointWrite:
    """What the kit hands a store's write preparation: the thread's value store and the kit's tools.

    ``saver`` is the store's own saver, ``values`` the value store the write's large values go to,
    ``encoding`` the store's value encoding and ``threshold`` the encoded size above which a value is
    stored once; ``None`` stores every value inline, and no preparation runs. ``shared`` holds the digest
    of every value the write references, with its encoding where the write has it.
    """

    saver: BaseCheckpointSaver
    config: RunnableConfig
    thread_id: str
    values: CheckpointValueStore
    encoding: ValueEncoding
    threshold: int | None
    shared: dict[str, tuple[str, bytes] | None] = field(default_factory=dict)

    def chunker(self) -> ValueChunker:
        """A chunker over the store's encoding and the threshold."""
        from tai42_kit.llm.checkpoint.chunking import ValueChunker

        return ValueChunker(self.encoding, self.threshold)

    def inline_form(self, encoded: tuple[str, bytes]) -> tuple[str, bytes]:
        """The ``(type, bytes)`` to hand the saver for a value the store's encoding encoded as ``encoded``.

        It is the form the saver's guarded serializer stores, so the saver reads it back.
        """
        return cast("_GuardedSerializer", self.saver.serde).inline_form(encoded)

    async def store(self, digests: Collection[str], blobs: Mapping[str, tuple[str, bytes]]) -> None:
        """Have every digest of ``digests`` held when the write lands, a missing one stored from ``blobs``."""
        self.shared.update({digest: blobs.get(digest) for digest in digests})

    async def put_missing(self, values: CheckpointValueStore | None = None) -> bool:
        """Re-arm every value the write references and store those its thread lacks; whether it lacked any.

        ``values`` is the value store to use in place of the write's own. A value the thread lacks and this write
        does not encode raises :class:`~tai42_kit.llm.checkpoint.chunking.CheckpointReferenceError` naming the
        thread and the digest.
        """
        from tai42_kit.llm.checkpoint.chunking import CheckpointReferenceError

        missing, unknown = await self.put_lacking(self.shared, self.values if values is None else values)
        if unknown:
            raise CheckpointReferenceError(
                f"checkpoint thread {self.thread_id!r} references a value {min(unknown)} it does not hold and this "
                "write does not encode"
            )
        return bool(missing)

    async def put_lacking(
        self, referenced: Mapping[str, tuple[str, bytes] | None], values: CheckpointValueStore
    ) -> tuple[set[str], set[str]]:
        """Re-arm every digest of ``referenced`` in ``values`` and store those the thread lacks from their encodings.

        Returns the digests the thread lacked, and those of them ``referenced`` holds no encoding of; where there is
        one, nothing is stored.
        """
        if not referenced:
            return set(), set()
        import asyncio

        missing = await values.touch(self.thread_id, referenced)
        encoded = {digest: blob for digest in missing if (blob := referenced[digest]) is not None}
        unknown = missing - encoded.keys()
        if encoded and not unknown:
            encoding = self.encoding
            stored = await asyncio.to_thread(lambda: {d: encoding.store_form(blob) for d, blob in encoded.items()})
            await values.put(self.thread_id, stored)
        return missing, unknown


class CheckpointProvider(ABC):
    """One checkpoint store's registration: its name, its facts, and the hooks the kit applies its features through.

    The kit calls the hooks and applies everything else itself, the same way for every store: the
    serialization guard, large values stored once per thread, the store-format gate, the retention
    views and the sweep. A hook receives the settings it needs as arguments.
    """

    # The ``LLM_PROVIDER_CHECKPOINT`` value: lowercase letters, digits, ``_`` and ``-``, a letter first.
    name: ClassVar[str]
    facts: ClassVar[CheckpointProviderFacts]
    # The settings class :meth:`open` builds when it is given no conn string; ``None`` when it builds none.
    default_connection: ClassVar[type[BaseSettings] | None] = None

    @abstractmethod
    async def open(self, conn_string: str | None) -> tuple[CheckpointResource, Callable[[], Awaitable[None]]]:
        """Open the store: its handle, its finished-thread ledger and its per-thread value store, set up.

        Returns the resource and the function that closes it. A ``None`` conn string means the store's
        default connection, or raises naming the setting to set.
        """

    @abstractmethod
    def saver(self, resource: CheckpointResource) -> BaseCheckpointSaver:
        """The store's saver over ``resource``, as the library builds it; the kit guards and wraps it."""

    async def saver_with_waiting(
        self, resource: CheckpointResource, waiting_minutes: int
    ) -> tuple[BaseCheckpointSaver, CheckpointValueStore]:
        """A saver over ``resource`` whose writes carry ``waiting_minutes`` as their key TTL, with its value store.

        The value store's writes carry the same TTL over the store's own key space. Required when the
        store's retention is ``native_ttl``.
        """
        raise NotImplementedError(f"the {self.name!r} checkpoint provider has no saver with its own waiting")

    async def keep_thread(self, resource: CheckpointResource, thread_id: str, until: datetime) -> None:
        """Keep every key ``thread_id`` holds in ``resource`` at least until ``until``, its shared values included.

        It shortens no life and creates no key. Required when the store's retention is ``native_ttl``, the
        only one the kit calls it for: every other store's threads never expire by themselves.
        """
        raise NotImplementedError(f"the {self.name!r} checkpoint provider keeps no thread longer")

    def check_thread_name(self, name: str) -> None:
        """Raise where the store cannot keep a thread of ``name``; nothing is written. Default: every name is kept."""
        return

    def serializer(
        self, saver: BaseCheckpointSaver, compress_threshold: int | None
    ) -> tuple[Any, CheckpointCodec | None]:
        """The serializer the kit guards on ``saver`` and the codec it installs around it.

        The codec writes and reads back every value the saver stores, a value the kit encoded ahead of
        the saver included. ``compress_threshold`` is ``LLM_PROVIDER_CHECKPOINT_INLINE_COMPRESS_BYTES``.
        Default: the saver's own serializer and no codec.
        """
        return saver.serde, None

    @abstractmethod
    def value_encoding(self, saver: BaseCheckpointSaver, compress_threshold: int | None) -> ValueEncoding:
        """How this store encodes a value for the chunker, its value store and the resolver.

        ``saver`` carries the guarded serializer.
        """

    async def prepare_checkpoint(
        self, write: CheckpointWrite, checkpoint: Checkpoint, new_versions: ChannelVersions
    ) -> tuple[Checkpoint, ChannelVersions]:
        """The checkpoint and versions the saver is handed; every value they reference is given to ``write.store``.

        Default: the kit's preparation for :attr:`facts`' ``channel_storage``. A store overrides it
        only with knowledge of its own saver's storage.
        """
        from tai42_kit.llm.checkpoint import shared_values

        return await shared_values.prepare_checkpoint(write, self.facts.channel_storage, checkpoint, new_versions)

    async def prepare_writes(
        self, write: CheckpointWrite, writes: Sequence[tuple[str, Any]]
    ) -> Sequence[tuple[str, Any]]:
        """The pending writes the saver is handed; every value they reference is given to ``write.store``.

        Default: every write value chunked and pre-encoded.
        """
        from tai42_kit.llm.checkpoint import shared_values

        return await shared_values.prepare_writes(write, writes)

    async def save[T](self, write: CheckpointWrite, land: Callable[[BaseCheckpointSaver], Awaitable[T]]) -> T:
        """Store the values ``write`` references and run ``land``, the library's write.

        A store that can makes the two one act: :meth:`delete_thread` of the same thread comes whole before it or
        whole after it. A store that cannot looks at the values again once the checkpoint has landed, and stores
        those a delete took in between. A value the thread lacks and ``write`` does not encode raises
        :class:`~tai42_kit.llm.checkpoint.chunking.CheckpointReferenceError`; a store of the second kind may then
        have left the checkpoint without it. ``land`` is given the saver to write through: the store's own, or a
        copy of it bound to the act. Default: for a store in this process, whose calls never wait. A store that
        another process or a connection answers overrides it.
        """
        while await write.put_missing():
            # Encoding a value waits, and a delete may have run meanwhile.
            pass
        return await land(write.saver)

    @abstractmethod
    async def delete_thread(self, saver: BaseCheckpointSaver, values: CheckpointValueStore, thread_id: str) -> None:
        """Delete every checkpoint, pending write and shared value of ``thread_id`` as one act of the store.

        ``saver`` and ``values`` are the store's, as :meth:`saver` or :meth:`saver_with_waiting` gave them. A delete
        that stops midway leaves all of them or none. A store whose saver cannot delete raises
        ``NotImplementedError``.
        """

    @abstractmethod
    async def recorded_generation(self, resource: CheckpointResource) -> int | None:
        """The store-format generation the store records, or ``None`` when it records none."""

    @abstractmethod
    async def record_generation(self, resource: CheckpointResource, generation: int) -> None:
        """Record ``generation`` unless one is recorded: concurrent first builds keep the first."""

    @abstractmethod
    async def holds_checkpoints(self, resource: CheckpointResource) -> bool:
        """Whether the store holds any checkpoint."""


_PROVIDERS: NamedFactoryRegistry[type[CheckpointProvider]] = NamedFactoryRegistry("Checkpoint provider")
_instances: dict[str, CheckpointProvider] = {}


def register_checkpoint_provider[P: type[CheckpointProvider]](cls: P) -> P:
    """Register ``cls`` under its ``name``; usable as a class decorator.

    Raises ``TypeError`` for a class that is not a :class:`CheckpointProvider`, misses a hook or
    declares facts that are not :class:`CheckpointProviderFacts`, and ``ValueError`` for a malformed
    name, a ``native_ttl`` store without :meth:`~CheckpointProvider.saver_with_waiting` or
    :meth:`~CheckpointProvider.keep_thread`, or a name another class holds. The same class registered again is a no-op.
    """
    if not (isinstance(cls, type) and issubclass(cls, CheckpointProvider)):
        raise TypeError(f"a checkpoint provider registration is a CheckpointProvider subclass, got {cls!r}")
    name = getattr(cls, "name", None)
    if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name):
        raise ValueError(f"checkpoint provider name {name!r} of {cls.__qualname__} must match {_NAME_PATTERN.pattern}")
    facts = getattr(cls, "facts", None)
    if not isinstance(facts, CheckpointProviderFacts):
        raise TypeError(f"checkpoint provider {name!r} declares facts {facts!r}, not CheckpointProviderFacts")
    if facts.retention == "native_ttl":
        for hook in ("saver_with_waiting", "keep_thread"):
            if getattr(cls, hook) is getattr(CheckpointProvider, hook):
                raise ValueError(
                    f"checkpoint provider {name!r} keeps threads by its keys' TTL (retention native_ttl) "
                    f"but defines no {hook}"
                )
    instance = cls()

    def _hold() -> None:
        _instances[name] = instance

    _PROVIDERS.register(name, cls, before_add=_hold)
    return cls


@contextmanager
def registrations_kept() -> Iterator[None]:
    """Run the block; on exit the registered checkpoint providers, and the instance held for each, are as on entry."""
    instances = dict(_instances)
    with _PROVIDERS.registrations_kept():
        try:
            yield
        finally:
            _instances.clear()
            _instances.update(instances)


def checkpoint_provider(name: str) -> CheckpointProvider:
    """The registration of ``name``; an unknown name raises :class:`UnknownCheckpointProviderError`."""
    try:
        _PROVIDERS.get(name)
    except KeyError:
        known = ", ".join(registered for registered, _cls in _PROVIDERS.items())
        raise UnknownCheckpointProviderError(f"Unsupported checkpoint provider: {name!r}; known: {known}") from None
    return _instances[name]


def checkpoint_providers() -> Mapping[str, CheckpointProviderFacts]:
    """A read-only, name-sorted view of every registered provider's facts."""
    return MappingProxyType({name: cls.facts for name, cls in _PROVIDERS.items()})


def checkpoint_provider_facts(provider: str) -> CheckpointProviderFacts:
    """Return the facts of ``provider``; an unknown name raises :class:`UnknownCheckpointProviderError`."""
    return checkpoint_provider(provider).facts


class _ConfiguredStore(TaiBaseSettings):
    """The deployment's store and its conn string alone: free text, so no other checkpoint setting stops the reading."""

    registry_exclude: ClassVar[bool] = True

    model_config = LLMProviderSettings.model_config

    checkpoint: str | None = LLMProviderSettings.model_fields["checkpoint"].default
    checkpoint_conn_string: str | None = None


def default_checkpoint_connection() -> type[BaseSettings] | None:
    """The settings class the deployment's store takes its connection from, read from the env as it is now.

    ``None`` with a conn string set, for a store that reads no such class, and for an unknown store.
    """
    configured = _ConfiguredStore()
    if configured.checkpoint_conn_string is not None:
        return None
    return next((cls.default_connection for name, cls in _PROVIDERS.items() if name == configured.checkpoint), None)


def durable_checkpoint_providers() -> frozenset[str]:
    """The providers whose checkpoints survive a process restart."""
    return frozenset(name for name, cls in _PROVIDERS.items() if cls.facts.durable)


def checkpoint_park_horizon(provider: str, retention: ThreadRetention | None = None) -> timedelta | None:
    """How long a park keeps its run's checkpoint on ``provider``; ``None`` when the store does not outlive the process.

    On a durable provider a park keeps the whole thread its waiting retention from then — the owner's
    declared one, else the platform's — so a park may wait at most that long.
    """
    if not checkpoint_provider_facts(provider).durable:
        return None
    if retention is not None:
        return timedelta(minutes=retention.waiting_minutes)
    return timedelta(minutes=llm_provider_settings().checkpoint_retention_waiting_minutes)


def latest_park_deadline(provider: str, retention: ThreadRetention | None = None) -> datetime | None:
    """The latest ask deadline a park taken now on ``provider`` can serve; ``None`` on a store dying with the process.

    The park keeps the whole thread :func:`checkpoint_park_horizon` from a moment at or after now. The
    latest deadline is the one whose :func:`checkpoint_needed_until` is the end of that time: a
    delivery at any moment the platform still holds the ask finds the checkpoint.
    """
    horizon = checkpoint_park_horizon(provider, retention)
    if horizon is None:
        return None
    return datetime.now(UTC) + horizon - _redelivery_horizon()


def checkpoint_needed_until(deadline: datetime) -> datetime:
    """Until when the checkpoint of a run waiting on an ask due at ``deadline`` is needed.

    The platform may deliver the ask's answer or expiry up to its redelivery horizon after the deadline.
    """
    return deadline + _redelivery_horizon()


def _redelivery_horizon() -> timedelta:
    return timedelta(seconds=tai42_app.interactions.redelivery_horizon_seconds())


def shared_value_threshold(provider: str) -> int | None:
    """The encoded size above which ``provider`` stores a checkpoint sub-value once per thread.

    ``None`` when every value is stored inline. ``LLM_PROVIDER_CHECKPOINT_SHARED_VALUES`` decides when
    it is set; unset, a store that copies channel values into every checkpoint stores them once, and a
    store that keeps a channel once per version does not.
    """
    facts = checkpoint_provider_facts(provider)
    settings = llm_provider_settings()
    switch = settings.checkpoint_shared_values
    on = facts.channel_storage == "per_checkpoint" if switch is None else switch
    return settings.checkpoint_shared_value_bytes if on else None
