"""Per-event-loop, epoch-aware pooling for shared driver clients."""

import asyncio
import contextvars
import json
import logging
import threading
from asyncio import AbstractEventLoop
from collections.abc import AsyncIterator, Callable, Collection, Hashable
from contextlib import asynccontextmanager
from typing import cast
from weakref import WeakKeyDictionary

from tai42_contract.errors import ClientConnectError, ClientDisconnectedError, ClientRequestNotRunError

from tai42_kit.clients.background_end import end_in_background
from tai42_kit.clients.client_entry import ClientEntry
from tai42_kit.clients.create_lock import CreateLock
from tai42_kit.clients.epoch_watch import tell_epoch_watchers
from tai42_kit.clients.scope import connection_scope
from tai42_kit.loop_closing import loop_is_closing, refuse_lease_on_closing_loop
from tai42_kit.utils.uncancellable_wait import finish_through_cancellation

logger = logging.getLogger(__name__)

# The connection scope a client is leased under (``None`` for none), and its identity as JSON.
PoolKey = tuple[Hashable | None, str]

# Clients are cached per event loop (async pools are bound to the loop that
# created them), per epoch, and per PooledClient subclass + connection key. The
# epoch is the outer key: a retired epoch's pools stay reachable until their
# leases drain while new leases pool under the current epoch. Keyed off the loop
# in a WeakKeyDictionary so a loop's caches drop when the loop is collected — no
# attribute is stashed on the loop object. The connection scope is the key's first
# part. The epoch never enters the key (that would break the close(**kwargs)
# round-trip); it is the dict layer above it.
_loop_clients: "WeakKeyDictionary[AbstractEventLoop, dict[int, dict[type, dict[PoolKey, ClientEntry]]]]" = (
    WeakKeyDictionary()
)
# The clients :meth:`PooledClient.close` and :meth:`PooledClient.close_where` dropped from their pool
# while leased, or while still being created for a caller: no new lease reaches them, and each closes on
# its last release or at the loop's shutdown.
_loop_evicted: "WeakKeyDictionary[AbstractEventLoop, dict[type, list[ClientEntry]]]" = WeakKeyDictionary()
_loop_locks: "WeakKeyDictionary[AbstractEventLoop, dict[tuple[int, type, PoolKey], CreateLock]]" = WeakKeyDictionary()

# The maps above are module-global and reached from many threads: each event loop
# of the process that leases a pooled client keys its own entry, and those loops
# can run on different threads at the same time (the process's main loop, a loop
# a worker thread runs of its own), so their clients touch these maps concurrently. WeakKeyDictionary
# is not thread-safe, so every EXPLICIT access to the OUTER maps — and every
# read/write of the epoch counter below — is serialized
# under this lock. The lock is held only around dict bookkeeping and the counter,
# never across an await (client creation/closing happens outside it). The lock is
# non-reentrant: no path holds it while calling a helper that re-acquires it, nor
# while running code of a client class or of a caller (a ``close_where`` match),
# which may read the client epoch and so take it. The
# lease paths also read the loop's closing mark under it, which takes
# :mod:`tai42_kit.loop_closing`'s own lock nested inside: the order is always this
# lock first, and ``loop_closing`` never takes this lock. The
# weak-ref cleanup of a collected loop's entry still fires off-lock on an
# arbitrary thread, but that removal is a single C-level op (atomic under the
# GIL). Inner per-loop dicts stay owned by their single loop.
_registry_lock = threading.Lock()

# The single process-wide epoch counter. It keys the pool maps above and (via
# ``current_client_epoch``) stamps cached settings instances — one counter for
# both, never a second. A plain int guarded by ``_registry_lock`` so a reload
# worker thread can advance it while the serving loop reads it.
_client_epoch = 0

# How long ``drain_epoch`` sleeps between lease-count polls while waiting for a
# retired epoch's leases to reach zero.
_DRAIN_POLL_SECONDS = 0.01

# Connection kwargs that name the owning namespace or the missing env var but
# neither select the connection nor configure the pool build. They never make two
# requests for one identity a conflict, so they are excluded from the build
# options compared on a cache hit.
_PASSENGER_KWARGS = frozenset({"env_prefix"})

# RuntimeError messages asyncio emits when a loop-bound resource is used after
# its event loop closed or from a different loop. Driver stacks that surface a
# dead session as a plain RuntimeError (curl_cffi, anyio) produce one of these;
# any other RuntimeError comes from caller code and must propagate untouched.
_LOOP_BOUND_ERROR_MARKERS = (
    "Event loop is closed",
    "attached to a different loop",
    "bound to a different event loop",
)


def is_loop_bound_runtime_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a RuntimeError signalling a closed/mismatched event loop."""
    return isinstance(exc, RuntimeError) and any(marker in str(exc) for marker in _LOOP_BOUND_ERROR_MARKERS)


def reject_unknown_connection_kwargs(client_label: str, kwargs: dict[str, object], allowed: frozenset[str]) -> None:
    """Reject connection kwargs a client does not understand, raising ``ValueError``.

    A pooled client keys its per-loop pool on its connection identity and reads the
    remaining kwargs as build options when the client is created. An unrecognized
    kwarg (typically a typo) is neither, so it would otherwise change the build
    silently — a mis-configured client the caller never asked for. The shared
    validation convention across the concrete impls: fail loudly, naming the
    offending keys and the allowed set.
    """
    unknown = sorted(set(kwargs) - allowed)
    if unknown:
        raise ValueError(f"{client_label} received unknown connection kwarg(s) {unknown}; allowed: {sorted(allowed)}")


def advance_client_epoch() -> int:
    """Advance the process-wide client epoch and return the epoch just retired.

    New ``current()`` leases pool under the new epoch; the retired epoch's pools
    stay live until their last lease releases, or until their loop closes them:
    the idle ones (``close_retired_clients``), or all at a deadline (``drain_epoch``).
    The keepers of loops nobody runs now are told
    (:mod:`tai42_kit.clients.epoch_watch`). The same counter stamps cached settings instances.
    """
    global _client_epoch
    with _registry_lock:
        retired = _client_epoch
        _client_epoch += 1
    tell_epoch_watchers()
    return retired


def current_client_epoch() -> int:
    """The current client epoch — the value new leases and settings stamps carry."""
    with _registry_lock:
        return _client_epoch


class PooledClient[T]:
    """A per-event-loop, per-epoch pool for a single driver client of type ``T``.

    Subclasses implement :meth:`_create` and :meth:`_close`; callers lease the shared client
    through :meth:`current`, which rebuilds it after a classified disconnection.
    """

    def _connect_seconds(self, **kwargs) -> float | None:  # noqa: ARG002 - a client with a connect bound may read it off its connection
        """How long creating the client of ``kwargs`` may take; ``None`` sets no bound."""
        return None

    def _connect_ran_out(self, seconds: float) -> ClientConnectError:
        """The error of a creation that did not end within its bound of ``seconds``."""
        return ClientConnectError(f"{type(self).__name__} connect did not complete within {seconds}s")

    def _idle_seconds(self, client: T) -> float | None:  # noqa: ARG002 - a client with an idle bound may read it off the built client
        """How long ``client``, just created, stays pooled without a lease; ``None`` keeps it as long as its epoch."""
        return None

    def _per_scope(self, **kwargs) -> bool:  # noqa: ARG002 - a client may decide its scope by its connection, as the MCP one does
        """Whether the client of ``kwargs`` is leased per :data:`~tai42_kit.clients.scope.connection_scope`.

        ``False`` for a client whose connections never open in a caller's context: one client serves every scope.
        """
        return True

    def _identity(self, **kwargs) -> dict:
        """The connection target this client pools on.

        Defaults to every kwarg except the message-only passengers — for a client
        whose whole configuration is the connection (no separate driver target), the
        configuration IS the identity, so a passenger like ``env_prefix`` (which only
        names the owning component) must never split its pool. A client with a distinct
        driver target and build-only options (a DSN with pool sizes) overrides this to
        the kwargs that select the connection, so those options stay out of the key and
        two callers that disagree on them share one pool rather than forking it.
        """
        return {key: value for key, value in kwargs.items() if key not in _PASSENGER_KWARGS}

    def pool_key(self, **kwargs) -> PoolKey:
        """The pool this client leases for ``kwargs``: two calls with equal keys share one pooled client."""
        scope = connection_scope.get() if self._per_scope(**kwargs) else None
        return scope, json.dumps(self._identity(**kwargs), sort_keys=True)

    def _default_build_options(self) -> dict:
        """The effective build options a caller who omits them ends up with.

        Merged UNDER the caller's own options in :meth:`_build_options`, so a caller
        that omits an option and a caller that passes that option's effective default
        resolve to the same build and share one pool. Defaults to none — a client
        whose omitted build options carry a meaningful default overrides this to
        declare them.
        """
        return {}

    def _build_options(self, **kwargs) -> dict:
        """The build kwargs that must agree across every caller of one identity.

        The client's effective defaults, overlaid with every caller-supplied kwarg
        that is neither identity nor a message-only passenger. Comparing the
        EFFECTIVE build — defaults filled in — means an omitted option and its
        default value are the same request; a cache hit whose effective build differs
        from a new request is a configuration conflict, raised loudly rather than
        served a second pool.
        """
        identity = self._identity(**kwargs)
        provided = {key: value for key, value in kwargs.items() if key not in identity and key not in _PASSENGER_KWARGS}
        return {**self._default_build_options(), **provided}

    def _describe_identity(self, **kwargs) -> str:
        """Human-readable identity for a conflict message.

        Defaults to the identity dict; a client whose identity carries a credential
        overrides this to mask it.
        """
        return str(self._identity(**kwargs))

    def _ensure_build_options_match(self, entry: "ClientEntry", kwargs: dict) -> None:
        """Raise if a cache hit was built with different build options than requested."""
        requested = self._build_options(**kwargs)
        if entry.build_options != requested:
            raise ValueError(
                f"{type(self).__name__} already pools {self._describe_identity(**kwargs)} with build options "
                f"{entry.build_options}, but this request asks for {requested}; one connection identity is one "
                f"pool, so its build options must match across every caller"
            )

    def _clients_for_loop(self, loop: AbstractEventLoop, epoch: int) -> dict[PoolKey, ClientEntry]:
        """This class's live pool dict for ``loop`` and ``epoch``, for a lease to look its client up in.

        A closing loop is refused with ``RuntimeError`` instead: its release may already have
        detached its pools, and a dict built anew here would hold a client nothing releases.
        """
        with _registry_lock:
            refuse_lease_on_closing_loop(loop, type(self).__name__, "lease a client")
            return self._class_pools(loop, epoch)

    def _class_pools(self, loop: AbstractEventLoop, epoch: int) -> dict[PoolKey, ClientEntry]:
        """This class's live pool dict for ``loop`` and ``epoch``, built on first use; the caller holds the lock."""
        per_loop = _loop_clients.get(loop)
        if per_loop is None:
            per_loop = {}
            _loop_clients[loop] = per_loop
        per_epoch = per_loop.get(epoch)
        if per_epoch is None:
            per_epoch = {}
            per_loop[epoch] = per_epoch
        return per_epoch.setdefault(self.__class__, {})

    def _standing_pool(self, loop: AbstractEventLoop, epoch: int) -> dict[PoolKey, ClientEntry]:
        """This class's pool dict for ``loop`` and ``epoch`` as it stands, an empty one where none was built.

        It builds none; the caller holds the lock.
        """
        return _loop_clients.get(loop, {}).get(epoch, {}).get(self.__class__, {})

    def _create_lock(self, loop: AbstractEventLoop, epoch: int, key: PoolKey) -> CreateLock:
        with _registry_lock:
            per_loop = _loop_locks.get(loop)
            if per_loop is None:
                per_loop = {}
                _loop_locks[loop] = per_loop
            lock = per_loop.get((epoch, self.__class__, key))
            if lock is None:
                lock = CreateLock()
                per_loop[(epoch, self.__class__, key)] = lock
            return lock

    def _creates_under(self, loop: AbstractEventLoop, epoch: int, key: PoolKey, lock: asyncio.Lock) -> bool:
        """Whether ``lock`` is still the create lock of ``key``: an eviction drops it.

        The caller holds the registry lock.
        """
        return _loop_locks.get(loop, {}).get((epoch, self.__class__, key)) is lock

    def _register(
        self, loop: AbstractEventLoop, epoch: int, key: PoolKey, lock: asyncio.Lock, entry: ClientEntry
    ) -> bool:
        """Register the entry of a client freshly created under ``lock``, or refuse it when its epoch or loop is over.

        The entry is pooled while ``lock`` is still the create lock of ``key``. An
        eviction during ``_create`` dropped it: the entry then joins the evicted ones,
        for its caller's lease alone, and closes when that lease ends.

        Returns whether it did: ``False`` when the epoch advanced during
        ``_create`` — the client then belongs to a now-retired (possibly already
        drained) epoch and must never land there — or the loop was marked
        closing during ``_create``, when no release would close a client pooled
        now. On ``False`` the caller closes the client. The checks and the write
        are one atomic step under the lock; the current epoch can never be
        drained, so a write here is safe from a concurrent ``drain_epoch``.
        """
        with _registry_lock:
            if epoch != _client_epoch or loop_is_closing(loop):
                return False
            if self._creates_under(loop, epoch, key, lock):
                self._class_pools(loop, epoch)[key] = entry
            else:
                _loop_evicted.setdefault(loop, {}).setdefault(self.__class__, []).append(entry)
            return True

    async def _acquire(self, loop: AbstractEventLoop, key: PoolKey, kwargs: dict) -> tuple[ClientEntry, int]:
        """Return the pooled entry for ``key`` under the current epoch, creating it once.

        Captures the epoch once and pools consistently under it: a client created
        under epoch N lands in epoch N's dict or is closed-and-retried, never
        orphaned in N+1. Creation is double-checked under a per-(epoch, class, key)
        lock so two concurrent first-use callers build exactly one client, and a creation
        that fails raises its error for its caller and for every one waiting on the lock. An eviction
        drops that lock: the client being created goes to its own caller alone, and a
        caller that waited on the lock starts over. A caller cancelled once the client
        exists still hands it over before re-raising.
        """
        while True:
            epoch = current_client_epoch()
            clients = self._clients_for_loop(loop, epoch)
            entry = clients.get(key)
            if entry is not None:
                self._ensure_build_options_match(entry, kwargs)
                return entry, epoch
            lock = self._create_lock(loop, epoch, key)
            async with lock.turn() as turn:
                # The captured epoch may have retired while we waited for the lock;
                # retry under the fresh epoch instead of resurrecting the dead
                # epoch's dict (setdefault would re-materialize an emptied pool for
                # a doomed create-and-refuse). An eviction may have dropped the lock
                # meanwhile: retry under the key's new one, which later callers share.
                with _registry_lock:
                    if epoch != _client_epoch or not self._creates_under(loop, epoch, key, lock):
                        continue
                # Re-fetch the live inner dict now that the lock is held:
                # _shutdown_all_clients()/drain_epoch may have detached this
                # epoch's pool between the capture above and acquiring the lock.
                # The re-check and any write below must see the LIVE dict so a
                # second waiter cannot orphan the first waiter's client.
                clients = self._clients_for_loop(loop, epoch)
                entry = clients.get(key)
                if entry is not None:
                    self._ensure_build_options_match(entry, kwargs)
                    return entry, epoch
                if turn.failure is not None:
                    raise turn.failure
                entry = await self._create_entry(loop, epoch, key, lock, kwargs)
                if entry is not None:
                    return entry, epoch

    async def _create_entry(
        self, loop: AbstractEventLoop, epoch: int, key: PoolKey, lock: CreateLock, kwargs: dict
    ) -> ClientEntry | None:
        """Create the client of ``key`` under the held ``lock`` and register it; ``None`` when it was closed instead."""
        build_options = self._build_options(**kwargs)
        # The client is shared by every later caller of this epoch on this loop,
        # so it is created under its scope and nothing else of the caller's: a task
        # its creation starts (a driver pool's workers) copies the context it is
        # created in, and would otherwise keep the first caller's state (its
        # request) for the client's whole life.
        context = contextvars.Context()
        context.run(connection_scope.set, key[0])
        creation = asyncio.create_task(self._create_in_bound(**kwargs), context=context)
        try:
            created = await creation
        except BaseException:
            # A caller cancelled while the creation runs cancels the creation
            # (``_create``'s own guard tears down what it opened). A caller
            # cancelled after the creation finished, before it resumed, gets the
            # cancellation instead of the client: the client is still handed
            # over (pooled, or closed when its epoch retired or its loop is
            # closing) before the cancellation propagates. One evicted during
            # its creation has no lease whose end would close it, so it is
            # closed here.
            if creation.done() and not creation.cancelled():
                failure = creation.exception()
                if failure is None:
                    created = creation.result()
                    entry = ClientEntry(created, self, build_options, self._idle_seconds(created))
                    if await self._register_or_close(loop, epoch, key, lock, entry):
                        await self._after_release(loop, epoch, key, entry)
                elif isinstance(failure, Exception):
                    lock.fail_waiting(failure)
            raise
        # ``_create`` awaited, so the epoch may have advanced, a
        # shutdown/drain may have detached the pool and the loop may have
        # been marked closing. ``_register`` re-reads all three atomically:
        # it lands the client in the LIVE current-epoch dict, or refuses
        # (epoch retired, loop closing) so it is closed and the caller retries
        # rather than orphan it in a dict nothing drains; on a closing loop the
        # retry's lookup raises the refusal.
        entry = ClientEntry(created, self, build_options, self._idle_seconds(created))
        return entry if await self._register_or_close(loop, epoch, key, lock, entry) else None

    async def _create_in_bound(self, **kwargs) -> T:
        """Create the client within :meth:`_connect_seconds`; the door every creation of a client goes through."""
        seconds = self._connect_seconds(**kwargs)
        if seconds is None:
            return await self._create(**kwargs)
        bound = asyncio.timeout(seconds)
        try:
            async with bound:
                return await self._create(**kwargs)
        except TimeoutError as exc:
            if not bound.expired():
                raise
            raise self._connect_ran_out(seconds) from exc

    async def _register_or_close(
        self, loop: AbstractEventLoop, epoch: int, key: PoolKey, lock: asyncio.Lock, entry: ClientEntry
    ) -> bool:
        """Register a created client's ``entry`` under ``epoch``, or close the client; whether it is registered.

        One evicted during its creation is not pooled: it closes when its caller's lease ends.
        ``False`` once the client is closed because its epoch has retired or its loop is closing.
        """
        registered = self._register(loop, epoch, key, lock, entry)
        if not registered:
            await self._close_to_its_end(cast("T", entry.client))
        return registered

    @asynccontextmanager
    async def current(self, **kwargs) -> AsyncIterator[T]:
        """Lease the pooled client for ``kwargs``, creating it on first use.

        A disconnection inside the body evicts and closes the client and raises
        :class:`ClientDisconnectedError`, as :class:`ClientRequestNotRunError` where the request
        it was lost on is known not to have been run (:meth:`_request_was_not_run`); the next
        lease rebuilds it. On a loop its end has
        marked closing (:mod:`tai42_kit.loop_closing`) a new lease raises
        ``RuntimeError``; a lease held from before keeps its client.
        """
        loop = asyncio.get_running_loop()
        key = self.pool_key(**kwargs)
        entry, epoch = await self._acquire(loop, key, kwargs)
        entry.lease()
        try:
            yield cast("T", entry.client)
        except BaseException as e:
            self._classify_error(e)
            alone = entry.leases == 1 and not entry.lease_failed
            entry.lease_failed = True
            # Only errors the predicate classifies as a disconnection evict the
            # client; everything else (including cancellation) re-raises untouched.
            if not self._is_disconnection_error(e):
                raise
            # Disconnection eviction is exempt from close-on-last-release: a client
            # classified as disconnected closes immediately regardless of live
            # leases. Concurrent leases surface a ClientDisconnectedError of their own
            # and the re-fetch discipline rebuilds a fresh client.
            not_run = self._request_was_not_run(e, alone=alone)
            if self._detach(loop, epoch, key, entry):
                try:
                    await self._close_to_its_end(cast("T", entry.client))
                except Exception:
                    logger.debug("Failed to close disconnected client %s", type(entry.client).__name__, exc_info=True)
            lost = ClientRequestNotRunError if not_run else ClientDisconnectedError
            raise lost(
                f"{type(entry.client).__name__} disconnected and was removed from the cache. "
                f"The next use creates a new client. (Original error: {e})"
            ) from e
        finally:
            entry.leases -= 1
            await self._after_release(loop, epoch, key, entry)

    def _classify_error(self, exc: BaseException) -> None:
        """Stamp an error raised inside a lease with what the client's transport declares about it.

        A no-op here; a client whose driver signals its failures by value overrides it.
        """

    def _request_was_not_run(self, exc: BaseException, *, alone: bool) -> bool:  # noqa: ARG002 - a driver that can tell reads the error and the lease
        """Whether the server cannot have run the request a lease lost its client on, ``exc`` the disconnection.

        ``alone`` is whether no other lease can have had a request on the client, so that a failure of
        the whole client is this lease's own. ``False`` here: the driver does not tell.
        """
        return False

    def _detach(self, loop: AbstractEventLoop, epoch: int, key: PoolKey, entry: ClientEntry) -> bool:
        """Mark the entry closing and drop it from its pool, or from the evicted; return whether WE closed it.

        Returns ``False`` if another path (drain force-close) already claimed the
        teardown, so the caller does not close a client twice.
        """
        with _registry_lock:
            already = entry.closing
            entry.mark_closing()
            clients = self._standing_pool(loop, epoch)
            if clients.get(key) is entry:
                del clients[key]
            self._drop_evicted(loop, entry)
            return not already

    def _drop_create_locks(self, loop: AbstractEventLoop, epoch: int, keys: Collection[PoolKey]) -> None:
        """Drop the create lock of each of ``keys`` that has one; the caller holds the registry lock.

        A client being created under a dropped one is evicted as it registers, and who waited on it creates anew.
        """
        locks = _loop_locks.get(loop, {})
        for key in keys:
            locks.pop((epoch, self.__class__, key), None)

    def _keys(self, loop: AbstractEventLoop, epoch: int) -> set[PoolKey]:
        """The keys of this class's clients in ``epoch``: pooled, still being created, or created before and gone.

        Each has its create lock: only an eviction and the epoch's drain drop one, and the pooled client with it.
        """
        with _registry_lock:
            return {key for of, cls, key in _loop_locks.get(loop, {}) if (of, cls) == (epoch, self.__class__)}

    def _evict(self, loop: AbstractEventLoop, clients: dict[PoolKey, ClientEntry], key: PoolKey) -> ClientEntry | None:
        """Drop the entry of ``key`` from its pool ``clients``; the caller holds the lock.

        Returns an entry no lease holds, marked closing, for the caller to close now; ``None`` for a held one, which
        closes on its last release.
        """
        entry = clients.pop(key)
        if entry.leases > 0:
            _loop_evicted.setdefault(loop, {}).setdefault(self.__class__, []).append(entry)
            return None
        entry.mark_closing()
        return entry

    def _drop_evicted(self, loop: AbstractEventLoop, entry: ClientEntry) -> bool:
        """Drop ``entry`` from the loop's evicted entries; whether it was one. The caller holds the lock."""
        evicted = _loop_evicted.get(loop, {}).get(self.__class__, [])
        if entry not in evicted:
            return False
        evicted.remove(entry)
        return True

    async def _after_release(self, loop: AbstractEventLoop, epoch: int, key: PoolKey, entry: ClientEntry) -> None:
        """Close a retired epoch's client, or an evicted one of any epoch, once its last lease releases.

        A current-epoch client still pooled stays pooled, for its idle time where it has one; the others close on the
        release that drops their lease count to zero (unless a drain or a shutdown
        already claimed them).
        """
        with _registry_lock:
            if entry.leases > 0 or entry.closing:
                return
            if not self._drop_evicted(loop, entry):
                if epoch == _client_epoch:
                    if entry.idle_seconds is not None:
                        entry.idle_end = loop.call_later(entry.idle_seconds, self._close_idle, loop, epoch, key, entry)
                    return
                clients = self._standing_pool(loop, epoch)
                if clients.get(key) is not entry:
                    return
                del clients[key]
            entry.mark_closing()
        # A cleanup close failure on lease release must not mask the caller body's
        # in-flight exception (nor inject an error into a clean return); isolate it
        # as the disconnection path and drain/shutdown already do.
        try:
            await self._close_to_its_end(cast("T", entry.client))
        except Exception:
            logger.exception("Error closing released client %s", type(entry.client).__name__)

    def _close_idle(self, loop: AbstractEventLoop, epoch: int, key: PoolKey, entry: ClientEntry) -> None:
        """Drop a client no lease took for its idle time from its pool, and close it in the background."""
        if self._detach(loop, epoch, key, entry):
            end_in_background(
                self._close_to_its_end(cast("T", entry.client)), what=f"closing an idle {type(self).__name__} client"
            )

    async def close(self, **kwargs) -> None:
        """Drop the current epoch's client for ``kwargs`` in the current scope, pooled or being created, and close it.

        One a lease still holds takes no new lease and closes on its last release; one still being
        created serves the caller it is created for alone, and closes when that caller's lease ends.
        """
        loop = asyncio.get_running_loop()
        epoch = current_client_epoch()
        key = self.pool_key(**kwargs)
        with _registry_lock:
            self._drop_create_locks(loop, epoch, (key,))
            clients = self._standing_pool(loop, epoch)
            if key not in clients:
                return
            idle = self._evict(loop, clients, key)
        if idle is not None:
            await self._close_to_its_end(cast("T", idle.client))

    async def close_where(self, match: Callable[[dict], bool]) -> int:
        """Drop and close every client of the current epoch, of every scope, whose identity ``match`` accepts.

        Returns how many were pooled.

        ``match`` reads a client's identity: the kwargs it pools on (:meth:`_identity`).
        Every match is dropped, and one no lease holds is closed now, whatever an earlier close
        raised; the failures are raised together after the last. A held one is counted too: it
        takes no new lease and closes on its last release. One still being created is dropped
        too, but not counted: it serves the caller it is created for alone, and closes when that
        caller's lease ends.
        """
        loop = asyncio.get_running_loop()
        epoch = current_client_epoch()
        # Nothing awaits between the reading of the keys and the eviction, so no client of this loop is
        # created or pooled in between.
        matched = {key for key in self._keys(loop, epoch) if match(json.loads(key[1]))}
        with _registry_lock:
            self._drop_create_locks(loop, epoch, matched)
            clients = self._standing_pool(loop, epoch)
            dropped = 0
            idle: list[ClientEntry] = []
            for key, entry in list(clients.items()):
                if key not in matched:
                    continue
                dropped += 1
                if self._evict(loop, clients, key) is not None:
                    idle.append(entry)
        errors: list[Exception] = []
        await _close_detached(idle, errors)
        if errors:
            raise ExceptionGroup(f"Errors closing pooled {type(self).__name__} clients", errors)
        return dropped

    async def _create(self, **kwargs) -> T:
        raise NotImplementedError

    async def _close(self, client: T) -> None:
        raise NotImplementedError

    async def _close_to_its_end(self, client: T) -> None:
        """Close ``client`` through every cancellation of the caller; the door every close of a client goes through.

        A cancellation met during the close is raised once the close has ended, a close failure noted on it.
        """
        await finish_through_cancellation(self._close(client), what=f"closing a {type(self).__name__} client")

    def _disconnection_exceptions(self) -> tuple[type[BaseException], ...]:
        # Cancellation is deliberately excluded: a cancelled ``current()`` body
        # must re-raise ``CancelledError`` so the await point unwinds, never be
        # converted into ``ClientDisconnectedError``. Concrete clients override
        # this with their driver's real disconnection set.
        return (ConnectionError,)

    def _is_disconnection_error(self, exc: BaseException) -> bool:
        # Predicate ``current()`` consults to decide whether an error from the
        # body means the pooled client is dead (evict + close + wrap in
        # ``ClientDisconnectedError``) or is an ordinary caller error
        # (propagate untouched). Defaults to an isinstance check against
        # ``_disconnection_exceptions()``; clients whose drivers signal
        # disconnection through a broad exception type (e.g. a plain
        # ``RuntimeError``) override this to also match by message.
        return isinstance(exc, self._disconnection_exceptions())


def _claim(entries: list[ClientEntry]) -> list[ClientEntry]:
    """Mark each of ``entries`` closing, for the caller, who holds the lock, to close; returns them."""
    for entry in entries:
        entry.mark_closing()
    return entries


def _detached_batch(per_epochs: list[dict[type, dict[PoolKey, ClientEntry]]]) -> list[ClientEntry]:
    """Every pooled client of detached epoch maps, each marked closing and each map emptied.

    The caller holds the lock it detached the maps under, so no other path closes one of them.
    """
    batch: list[ClientEntry] = []
    for per_epoch in per_epochs:
        for clients in per_epoch.values():
            batch.extend(_claim(list(clients.values())))
            clients.clear()
    return batch


async def _close_detached(batch: list[ClientEntry], errors: list[Exception]) -> None:
    """Close each detached entry through its creator, collecting each failure into ``errors``.

    The whole batch is closed through every cancellation of the caller; the first cancellation met is raised after
    the last close.
    """
    await finish_through_cancellation(_close_each(batch, errors), what="closing detached clients")


async def _close_each(batch: list[ClientEntry], errors: list[Exception]) -> None:
    for entry in batch:
        try:
            await entry.creator._close_to_its_end(entry.client)
        except Exception as e:
            logger.exception("Error closing client %s", type(entry.client).__name__)
            errors.append(e)


async def _wait_for_epoch_leases(loop: AbstractEventLoop, epoch: int, deadline: float) -> None:
    """Poll ``epoch``'s held leases to zero, or until ``deadline`` seconds elapse."""
    end = loop.time() + deadline
    while True:
        with _registry_lock:
            per_loop = _loop_clients.get(loop)
            per_epoch = per_loop.get(epoch) if per_loop is not None else None
            # Poll HELD LEASES, not pooled presence: an idle 0-lease retired client
            # never fires another release event, so waiting on its presence would
            # burn the whole deadline — it must fall straight through to force-close.
            pending = per_epoch is not None and any(
                entry.leases > 0 for clients in per_epoch.values() for entry in clients.values()
            )
        if not pending or loop.time() >= end:
            break
        await asyncio.sleep(_DRAIN_POLL_SECONDS)


def _detach_epoch(loop: AbstractEventLoop, epoch: int) -> list[ClientEntry]:
    """Atomically pop ``epoch``'s pools and its epoch-scoped locks; return its clients, for the caller to close.

    Each is marked closing under the lock it leaves the pool under, so a concurrent
    lease release or disconnection closes nothing and no client is closed twice.
    """
    with _registry_lock:
        per_loop = _loop_clients.get(loop)
        per_epoch = per_loop.pop(epoch, None) if per_loop is not None else None
        _drop_epoch_locks(loop, epoch)
        return _detached_batch([per_epoch] if per_epoch is not None else [])


def _drop_epoch_locks(loop: AbstractEventLoop, epoch: int) -> None:
    """Drop every create lock of ``epoch`` on ``loop``; the caller holds the registry lock."""
    locks = _loop_locks.get(loop, {})
    for lock_key in [k for k in locks if k[0] == epoch]:
        del locks[lock_key]


def _detach_idle(loop: AbstractEventLoop, epoch: int) -> list[ClientEntry]:
    """Take ``epoch``'s clients no lease holds out of their pools, each marked closing, for the caller to close."""
    idle: list[ClientEntry] = []
    with _registry_lock:
        for clients in _loop_clients.get(loop, {}).get(epoch, {}).values():
            unleased = [key for key, entry in clients.items() if entry.leases == 0]
            idle.extend(clients.pop(key) for key in unleased)
        _drop_epoch_locks(loop, epoch)
        return _claim(idle)


async def close_retired_clients(epoch: int) -> None:
    """Close the retired ``epoch``'s clients of the running loop that no lease holds.

    A held one closes on its last release. The current epoch is refused with ``ValueError``: its clients
    still serve. Every close is tried even after a failure; the failures are raised together as one
    ``ExceptionGroup``.
    """
    if epoch == current_client_epoch():
        raise ValueError(f"cannot close the clients of the current client epoch {epoch}")
    errors: list[Exception] = []
    await _close_detached(_detach_idle(asyncio.get_running_loop(), epoch), errors)
    if errors:
        raise ExceptionGroup(f"Errors closing the idle clients of client epoch {epoch}", errors)


async def drain_epoch(epoch: int, deadline: float) -> None:
    """Drain and close a retired epoch's client pools for the running loop.

    Waits up to ``deadline`` seconds for every leased client of ``epoch`` to reach
    zero leases (each closes itself on its last release), then force-closes any
    that remain regardless of held leases, collecting failures into an
    ``ExceptionGroup`` so none is dropped. Must run on the loop that owns the
    pools; the current epoch cannot be drained.
    """
    loop = asyncio.get_running_loop()
    with _registry_lock:
        if epoch == _client_epoch:
            raise ValueError(f"cannot drain the current client epoch {epoch}")
        per_loop = _loop_clients.get(loop)
        present = per_loop is not None and epoch in per_loop
    if not present:
        return

    await _wait_for_epoch_leases(loop, epoch, deadline)

    errors: list[Exception] = []
    await _close_detached(_detach_epoch(loop, epoch), errors)
    if errors:
        raise ExceptionGroup(f"Errors force-closing client epoch {epoch}", errors)


async def _shutdown_all_clients() -> None:
    """Close every live client pool for the running event loop.

    Sweeps every epoch of the per-loop class-keyed cache and closes each pooled
    client, and each evicted one a lease still holds — process-teardown semantics,
    independent of leases. Closes are
    best-effort — failures are collected and raised together, never silently
    dropped. On a loop its end has marked closing (:mod:`tai42_kit.loop_closing`)
    no lease builds a pool for it again; on a loop that lives on, the next lease
    builds a fresh pool and the loop's next release closes it.
    """
    # Always called from within a running loop (it is async); get_running_loop
    # raises loudly if that invariant is ever broken.
    loop = asyncio.get_running_loop()
    # Detach this loop's pools atomically, then close their clients without
    # holding the registry lock across the awaits. Each client is marked closing
    # under the lock it leaves its map under, so a concurrent lease release or
    # disconnection closes nothing and no client is closed twice.
    with _registry_lock:
        per_loop = _loop_clients.pop(loop, {})
        evicted = _loop_evicted.pop(loop, {})
        batch = _detached_batch(list(per_loop.values()))
        for entries in evicted.values():
            batch.extend(_claim(entries))
    if not batch:
        return

    errors: list[Exception] = []
    await _close_detached(batch, errors)

    if errors:
        raise ExceptionGroup("Errors while shutting down clients", errors)
