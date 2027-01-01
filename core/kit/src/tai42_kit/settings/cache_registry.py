"""Central registry of cached settings accessors so every cached singleton can be dropped in one call.

``reset_all_settings`` drops every cached settings singleton at once (the
live-reload soft restart re-reads env then resets here).

Each constructed ``BaseSettings`` instance whose values can change within the process
is stamped with the epoch it was born under and recorded in a weakref roster, so
``sweep_stale_settings`` can find any instance of a retired epoch that a holder is
still keeping alive past a reset — a stale-config leak, reported loudly and never
dropped. An instance whose values change only by a process respawn or restart can
never hold stale config, so it is never rostered.
"""

import contextlib
import functools
import gc
import inspect
import logging
import sys
import threading
import types
import weakref
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from pydantic_settings import BaseSettings
from tai42_contract.config.settings import SettingsAccessor

from tai42_kit.settings.base import TaiBaseSettings
from tai42_kit.settings.env_file import EnvFileIdentity, env_file_identity, env_file_in_effect
from tai42_kit.settings.respawn_class_env import changes_only_by_respawn

logger = logging.getLogger(__name__)


@dataclass(eq=False, frozen=True)
class _Accessor:
    """The one registration of a cached settings accessor under its qualified name.

    ``wrapper`` is the cached accessor every holder of the name calls, ``clear`` drops its
    cache, ``constructor`` reads the function it builds a value with, ``rebind`` points it at
    another (and drops its cache), and ``keyed`` tells a one-argument accessor from a
    zero-argument one.
    """

    key: str
    wrapper: Callable
    clear: Callable[[], None]
    constructor: Callable[[], Callable]
    rebind: Callable[[Callable], None]
    keyed: bool


# Keyed by qualified name: an accessor's identity is its name, so a module re-import
# re-binds the one registration instead of growing the registry.
_CACHE_CLEARS: dict[str, _Accessor] = {}
_RESET_HOOKS: dict[str, Callable[[], None]] = {}

# Epoch stamp written on each constructed settings instance via
# ``object.__setattr__`` — invisible to ``model_dump`` (which iterates
# ``model_fields`` only) and weakref-safe. The roster is a list of weakrefs
# (settings instances are unhashable, so no set/dict) pruned by callback as
# instances die, leaving only the still-live ones for the sweep to inspect.
# Every append/remove/snapshot of the roster, and every birth number, is
# serialized under ``_roster_lock``, reached concurrently as settings are
# constructed and swept across threads.
_EPOCH_STAMP_ATTR = "__tai_settings_epoch__"
# Birth number written beside the epoch stamp: a process-wide count of stamped
# instances, so a caller can tell the instances constructed after a mark apart.
_BIRTH_ATTR = "__tai_settings_birth__"
_last_birth = 0
_stamp_roster: "list[weakref.ref[BaseSettings]]" = []
# An RLock, not a plain Lock: the ``_prune_roster`` weakref callback can fire
# during the ``append`` in ``_stamp_settings`` (a gc triggered on the same thread
# while the lock is held), which a non-reentrant Lock would deadlock.
_roster_lock = threading.RLock()
# How often every cached settings was dropped, serialized under ``_roster_lock`` too.
_generation = 0


def _key(fn: Callable) -> str:
    return f"{fn.__module__}.{fn.__qualname__}"


def _current_epoch() -> int:
    # The single process-wide epoch lives in ``clients.base``; import lazily so
    # this module (imported while ``settings`` initialises) takes no import-time
    # dependency on the clients package.
    from tai42_kit.clients.base import current_client_epoch

    return current_client_epoch()


def _prune_roster(dead: "weakref.ref") -> None:
    with _roster_lock, contextlib.suppress(ValueError):
        _stamp_roster.remove(dead)


def _stamp_settings(value: object) -> None:
    """Stamp a constructed settings instance with the current epoch and roster it.

    Only ``BaseSettings`` instances are stamped. The non-model accessors return
    primitives (``str``/``float``/``None`` — e.g. skeleton ``config_mode() ->
    str``) that support neither ``object.__setattr__`` nor ``weakref``, and a
    captured primitive is an immutable stale VALUE the sweep could never reach; so
    those are skipped. They are few, core-owned, and recycle/excluded-class, so
    the miss is acceptable. An instance whose every value changes only by a process
    respawn or restart (:func:`~tai42_kit.settings.respawn_class_env.changes_only_by_respawn`)
    can never be stale within the process, so it is not a candidate and is neither
    stamped nor rostered.
    """
    global _last_birth
    if not isinstance(value, BaseSettings) or changes_only_by_respawn(type(value)):
        return
    object.__setattr__(value, _EPOCH_STAMP_ATTR, _current_epoch())
    with _roster_lock:
        _last_birth += 1
        object.__setattr__(value, _BIRTH_ATTR, _last_birth)
        _stamp_roster.append(weakref.ref(value, _prune_roster))


def settings_birth_mark() -> int:
    """The birth number of the most recently stamped settings instance (0 before any).

    Every instance stamped after this call has a larger birth number, so the mark
    separates what was constructed before it from what is constructed after it
    (see :func:`restamp_settings_born_after`).
    """
    with _roster_lock:
        return _last_birth


def restamp_settings_born_after(mark: int) -> None:
    """Stamp every live settings instance constructed after ``mark`` with the current epoch.

    A serving generation built off to the side reads its settings while the epoch it
    will serve under is not yet current, so those instances carry the epoch it
    replaces. Once its epoch is current, the builder re-stamps everything constructed
    since the mark it took when the build began: a sweep of the replaced epoch then
    judges only the instances read before the build, and the new generation's own
    instances are judged when its epoch retires.
    """
    epoch = _current_epoch()
    with _roster_lock:
        roster = list(_stamp_roster)
    for ref in roster:
        instance = ref()
        if instance is not None and getattr(instance, _BIRTH_ATTR, 0) > mark:
            object.__setattr__(instance, _EPOCH_STAMP_ATTR, epoch)


def _registered(key: str, fn: Callable, *, keyed: bool) -> _Accessor | None:
    """Re-bind the registration already held under ``key`` to ``fn``; ``None`` when the key is new.

    A module re-import defines the accessor again under the same qualified name. Every holder
    of the name — the re-imported module and any object the earlier import built, which still
    resolves the name it was built with — calls the one registered wrapper, so after the next
    reset they all read the current configuration. A name re-registered with the other call
    shape (zero-argument vs one-argument) cannot share the wrapper and is refused. A caller that
    gives the re-import up binds the accessor back (:mod:`~tai42_kit.settings.registrations`).
    """
    existing = _CACHE_CLEARS.get(key)
    if existing is None:
        return None
    if existing.keyed is not keyed:
        kinds = ("a one-argument", "a zero-argument") if existing.keyed else ("a zero-argument", "a one-argument")
        raise TypeError(
            f"settings accessor {key!r} is registered as {kinds[0]} accessor; it cannot become {kinds[1]} one"
        )
    existing.rebind(fn)
    return existing


class _Values:
    """A cached accessor's constructor and the values it built.

    ``drop`` replaces ``kept`` rather than emptying it, so a value whose build began before the
    drop lands in the replaced one and is never served. A build takes ``kept`` before it takes
    ``build``, and ``rebind`` sets them the other way round, so no kept value is of an earlier
    constructor.
    """

    __slots__ = ("build", "kept")

    def __init__(self, build: Callable) -> None:
        self.build = build
        self.kept: dict[Any, Any] = {}

    def constructor(self) -> Callable:
        return self.build

    def drop(self) -> None:
        self.kept = {}

    def rebind(self, build: Callable) -> None:
        self.build = build
        self.drop()


def settings_cache[V](fn: Callable[[], V]) -> SettingsAccessor[V]:
    """Cache a zero-arg settings accessor, register it for reset, and epoch-stamp it.

    Stamping happens on the CONSTRUCTION path (cache miss), so the stamp records
    the epoch the instance was born under; a cached hit returns the same stamped
    instance, and a reset clears the cache so the next call rebuilds and re-stamps
    under the then-current epoch. A value whose build began before a reset is returned to its
    caller and not kept.

    One accessor exists per qualified name: decorating a function whose name is already
    registered (a module re-import) re-binds that accessor to the new function, clears its
    cache and returns the same wrapper.
    """
    key = _key(fn)
    existing = _registered(key, fn, keyed=False)
    if existing is not None:
        return cast(SettingsAccessor[V], existing.wrapper)
    values = _Values(fn)

    @functools.wraps(fn)
    def cached() -> Any:
        kept = values.kept
        if None in kept:
            return kept[None]
        value = values.build()
        _stamp_settings(value)
        kept[None] = value
        return value

    cast(Any, cached).cache_clear = values.drop

    def _rebind(new_fn: Callable) -> None:
        functools.update_wrapper(cached, new_fn)
        values.rebind(new_fn)

    _CACHE_CLEARS[key] = _Accessor(
        key=key, wrapper=cached, clear=values.drop, constructor=values.constructor, rebind=_rebind, keyed=False
    )
    return cast(SettingsAccessor[V], cached)


def _env_file_token() -> EnvFileIdentity | None:
    path = env_file_in_effect(TaiBaseSettings.tai_env_file)
    return None if path is None else env_file_identity(path)


def keyed_settings_cache[K: Hashable, V](fn: Callable[[K], V]) -> Callable[[K], V]:
    """Cache a one-argument settings accessor per key, cleared on reset and re-read when the env file changes.

    An entry is served while the env file keeps the identity it had when the entry
    was built; the env file is the one settings read
    (:func:`~tai42_kit.settings.env_file.env_file_in_effect`), so a file they do not read,
    such as the stored env, rebuilds nothing. ``reset_all_settings()`` drops every entry. A settings instance is
    epoch-stamped on construction like :func:`settings_cache`'s, and one whose build began before
    a reset is not kept. A build that raises
    stores nothing, so the next call builds again. One accessor exists per qualified name,
    re-bound by a re-import exactly as :func:`settings_cache`'s.
    """
    registry_key = _key(fn)
    existing = _registered(registry_key, fn, keyed=True)
    if existing is not None:
        return existing.wrapper
    values = _Values(fn)

    @functools.wraps(fn)
    def cached(key: K) -> V:
        kept: dict[K, tuple[EnvFileIdentity | None, V]] = values.kept
        token = _env_file_token()
        entry = kept.get(key)
        if entry is not None and entry[0] == token:
            return entry[1]
        value = values.build(key)
        _stamp_settings(value)
        kept[key] = (token, value)
        return value

    def _rebind(new_fn: Callable) -> None:
        functools.update_wrapper(cached, new_fn)
        values.rebind(new_fn)

    _CACHE_CLEARS[registry_key] = _Accessor(
        key=registry_key, wrapper=cached, clear=values.drop, constructor=values.constructor, rebind=_rebind, keyed=True
    )
    return cached


def register_settings_reset(fn: Callable[[], None]) -> Callable[[], None]:
    """Register a hook that resets settings-derived state on global reset."""
    _RESET_HOOKS[_key(fn)] = fn
    return fn


@dataclass(frozen=True)
class _CacheRegistrations:
    """Each registered accessor's constructor and each reset hook, by qualified name."""

    constructors: Mapping[str, Callable]
    hooks: Mapping[str, Callable[[], None]]


def _cache_registrations() -> _CacheRegistrations:
    """The accessors' constructors and the reset hooks as they stand now."""
    return _CacheRegistrations(
        constructors={key: accessor.constructor() for key, accessor in _CACHE_CLEARS.items()},
        hooks=dict(_RESET_HOOKS),
    )


def _restore_cache_registrations(before: _CacheRegistrations) -> None:
    """Bind each accessor of ``before`` to its constructor again and set each hook back; a later one stays."""
    for key, constructor in before.constructors.items():
        accessor = _CACHE_CLEARS[key]
        if accessor.constructor() is not constructor:
            accessor.rebind(constructor)
    _RESET_HOOKS.update(before.hooks)


def settings_generation() -> int:
    """How often every cached settings was dropped; two equal readings mean no reload fell between them."""
    with _roster_lock:
        return _generation


def reset_all_settings() -> None:
    """Drop every registered settings cache, then run the reset hooks."""
    global _generation
    with _roster_lock:
        _generation += 1
    for accessor in list(_CACHE_CLEARS.values()):
        accessor.clear()
    for hook in list(_RESET_HOOKS.values()):
        hook()


@dataclass(frozen=True)
class StaleHolder:
    """A still-live cached settings instance stamped with a retired epoch.

    ``settings_type`` and ``holders`` are ``module.qualname`` strings (the settings
    class, and the type of each object still referencing the instance).
    """

    settings_type: str
    epoch: int
    holders: tuple[str, ...]


def _describe_frame(kind: str, name: str, frame: types.FrameType | None) -> str:
    if frame is None:
        return f"{kind} {name}"
    return f"{kind} {name} ({frame.f_code.co_filename}:{frame.f_lineno})"


def describe_referrer(referrer: object) -> str:
    """Name an object that refers to another, showing no value it holds.

    A frame or a suspended coroutine/generator is named by its function and the line it
    stands at, so the name points at the code that keeps the other object; anything else
    is named by its type.
    """
    if isinstance(referrer, types.FrameType):
        return _describe_frame("frame", referrer.f_code.co_qualname, referrer)
    if isinstance(referrer, types.CoroutineType):
        return _describe_frame("coroutine", referrer.cr_code.co_qualname, referrer.cr_frame)
    if isinstance(referrer, types.GeneratorType):
        return _describe_frame("generator", referrer.gi_code.co_qualname, referrer.gi_frame)
    if isinstance(referrer, types.AsyncGeneratorType):
        return _describe_frame("async generator", referrer.ag_code.co_qualname, referrer.ag_frame)
    return f"{type(referrer).__module__}.{type(referrer).__qualname__}"


_SUSPENDABLE_CODE_FLAGS = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR


def _executing_frame_holders(instance: object, sweep_frame: types.FrameType) -> list[str]:
    """Name every executing plain-function frame, on any thread, that has ``instance`` as a local.

    An executing frame is not a gc referrer of its locals, so ``gc.get_referrers``
    cannot see it. Generator and coroutine frames are skipped here: their
    generator/coroutine object is a gc referrer and is named from there. The
    sweep's own frames (``sweep_frame`` and the frames it called) hold the
    instance only to inspect it, so they are skipped too.
    """
    own: list[types.FrameType] = []
    frame: types.FrameType | None = sys._getframe()
    try:
        while frame is not None and frame is not sweep_frame.f_back:
            own.append(frame)
            frame = frame.f_back
        found: list[str] = []
        for top in sys._current_frames().values():
            frame = top
            while frame is not None:
                if (
                    not frame.f_code.co_flags & _SUSPENDABLE_CODE_FLAGS
                    and not any(frame is mine for mine in own)
                    and any(value is instance for value in frame.f_locals.values())
                ):
                    found.append(_describe_frame("frame", frame.f_code.co_qualname, frame))
                frame = frame.f_back
        return found
    finally:
        own.clear()
        del frame


def _summarize_holders(instance: object, sweep_frame: types.FrameType) -> tuple[str, ...]:
    # The referrers list itself is this sweep's own scaffolding, never a holder.
    referrers = gc.get_referrers(instance)
    try:
        held_by = [describe_referrer(r) for r in referrers if r is not referrers]
    finally:
        del referrers
    return (*held_by, *_executing_frame_holders(instance, sweep_frame))


def _retired_instances(retired_epoch: int) -> list["weakref.ref[BaseSettings]"]:
    with _roster_lock:
        roster = list(_stamp_roster)
    return [ref for ref in roster if getattr(ref(), _EPOCH_STAMP_ATTR, None) == retired_epoch]


def sweep_stale_settings(retired_epoch: int) -> list[StaleHolder]:
    """Report every settings instance stamped with ``retired_epoch`` that something still holds.

    The roster holds only settings whose values can change within the process, so
    the sweep judges only those. Walks the roster for instances whose stamp is the retired epoch and are still
    alive. When any is found, cyclic garbage is collected first, so an instance
    that only unreachable objects keep (the finished frame of a cancelled task
    awaiting collection) is freed rather than reported. Each instance still alive
    after that is reachable, which is a stale-config leak: it is logged at ERROR
    naming its holders (a referrer's type, or the function and ``file:line`` of a
    frame or coroutine that keeps it) and returned, so a probe/e2e can assert zero.
    Nothing is dropped.
    """
    if retired_epoch >= _current_epoch():
        raise ValueError(
            f"sweep_stale_settings requires a retired epoch, but {retired_epoch} is the current or a future epoch"
        )
    if not _retired_instances(retired_epoch):
        return []
    gc.collect()
    sweep_frame = sys._getframe()
    stale: list[StaleHolder] = []
    for ref in _retired_instances(retired_epoch):
        instance = ref()
        if instance is None:
            continue
        stale.append(
            StaleHolder(
                settings_type=f"{type(instance).__module__}.{type(instance).__qualname__}",
                epoch=retired_epoch,
                holders=_summarize_holders(instance, sweep_frame),
            )
        )
        del instance
    del sweep_frame
    for holder in stale:
        logger.error(
            "Stale settings instance %s (epoch %d) still held by: %s",
            holder.settings_type,
            holder.epoch,
            ", ".join(holder.holders) or "<unknown>",
        )
    return stale
