"""Pooled Redis clients (async and sync) and typed seams over the redis-py async hash commands.

Identity model: one pooled client per full connection configuration per event loop —
the URL, the decode mode, ``max_connections``, the socket timeouts and the retry
options together. For redis-py these connection options ARE the client's contract: a
blocking stream reader and a command client on one URL are different clients, so a
configuration that differs in any of these values gets its own pooled client by
design rather than being forced to share one. ``env_prefix`` is a message-only
passenger — it names the owning component's env var when the URL is unset and never
splits a pool (the base pool keeps it out of the identity). A Redis client carries no
build options, so the pool's build-option conflict guard never fires for it.

Every Redis client the kit builds takes its ``from_url`` kwargs from
:func:`redis_from_url_kwargs` (or, for a door that brings its own connection string, its
behaviour half from :func:`redis_connection_options`): the one place a retry is built.
The retry is the kit's logged subclass of redis-py's ``Retry``, so every retried failure
logs a WARNING named by a setting, never by the URL. Every sync client that can carry
that retry is a :class:`KitSyncRedis`, whose pub/sub is a :class:`ReentrantPubSub`.

Every connection these clients use is a kit connection
(:mod:`tai42_kit.clients.impl.redis_connections`), whose whole connect (socket open,
handshake, connect callbacks) is one attempt of that retry, so a connection dropped during
its handshake is retried and logged like a refused one, and whose socket opens from an empty
context, never from the caller whose command opened it.

Every async client the kit builds comes from :func:`async_redis_from_url`.
On the asyncio selector loop (not uvloop), a reply larger than the stream reader's pause
threshold re-registers the connection's reader in the context of the request reading it,
which then stays held until the next such reply on that connection or the connection's close.
"""

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any, Self, TypeVar, cast
from urllib.parse import urlsplit

from redis import Redis as SyncRedis
from redis.asyncio import Redis as AsyncRedis
from redis.asyncio.client import Pipeline as AsyncPipeline
from redis.asyncio.client import PubSub as AsyncPubSub
from redis.asyncio.retry import Retry as AsyncRetry
from redis.backoff import AbstractBackoff, ExponentialBackoff, NoBackoff
from redis.client import PubSub as SyncPubSub
from redis.connection import Connection as SyncConnection
from redis.connection import parse_url
from redis.exceptions import AuthenticationError, MaxConnectionsError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.retry import Retry as SyncRetry
from tai42_contract.errors import ErrorKind, register_error_kind

from tai42_kit.clients.backoff import CONNECT_RETRY_BACKOFF_BASE_SECONDS, CONNECT_RETRY_BACKOFF_CAP_SECONDS
from tai42_kit.clients.base import PooledClient, reject_unknown_connection_kwargs
from tai42_kit.clients.impl.redis_connections import (
    EmptyContextConnectionPool,
    KitSyncConnectionPool,
    kit_sync_connection_class,
    run_unretried,
)
from tai42_kit.clients.settings import RedisConnectionSettingsBase
from tai42_kit.settings import NotConfiguredError, not_configured_message

logger = logging.getLogger(__name__)

# No connection was had or kept, or its server is still loading. A refused login is the server's own answer,
# though redis-py makes it a connection error.
register_error_kind(RedisConnectionError, ErrorKind.UNAVAILABLE, transport=True)
register_error_kind(RedisTimeoutError, ErrorKind.TIMED_OUT, transport=True)
register_error_kind(AuthenticationError, ErrorKind.UNKNOWN)

_T = TypeVar("_T")

type RedisConnect = Callable[[], AbstractAsyncContextManager[AsyncRedis]]
"""Opens the caller's async Redis connection for one step (a plugin's own pooled client)."""

# Connection kwargs a Redis client accepts — the JSON-serializable kwargs produced by
# ``RedisConnectionSettings.client_kwargs``. Every one but ``env_prefix`` is part of the
# pool identity: the URL, the decode mode, ``max_connections``, the socket timeouts and
# the retry options together select the pooled client. ``env_prefix`` rides along only to
# name the missing env var when the URL is unset (a passenger the base pool keeps out of
# the identity; dropped before ``from_url``). Anything else is a typo or a stray value and
# is rejected so it can't silently change the connection.
_ALLOWED_KWARGS = frozenset(
    {
        "url",
        "max_connections",
        "decode_responses",
        "socket_timeout",
        "socket_connect_timeout",
        "retry_on_timeout",
        "retry_attempts",
        "env_prefix",
    }
)

# The behaviour kwargs :func:`redis_connection_options` turns into redis-py kwargs: the
# socket timeouts and the retry options, with no connection identity.
_BEHAVIOUR_KWARGS = frozenset({"socket_timeout", "socket_connect_timeout", "retry_on_timeout", "retry_attempts"})

# The identity kwargs :func:`redis_from_url_kwargs` passes to ``from_url`` as they are.
_IDENTITY_KWARGS = ("url", "max_connections", "decode_responses")


def _validate_kwargs(kwargs: dict[str, Any]) -> None:
    _validate_url(kwargs)
    reject_unknown_connection_kwargs("Redis client", kwargs, _ALLOWED_KWARGS)


def _validate_url(kwargs: dict[str, Any]) -> None:
    if "url" not in kwargs:
        raise KeyError("Redis client requires a 'url' kwarg")
    url = kwargs["url"]
    if not url:
        env_prefix = kwargs.get("env_prefix") or ""
        raise NotConfiguredError(
            not_configured_message("the Redis connection", f"{env_prefix}REDIS_URL", "TAI_DEFAULT_REDIS_URL")
        )
    if not isinstance(url, str):
        raise TypeError("Redis client 'url' must be a string (e.g., 'redis://localhost:6379/0')")


class KitAsyncPubSub(AsyncPubSub):
    """redis-py's async ``PubSub`` that runs ``on_reconnect`` after each reconnect.

    The connection's retry reconnects a dropped pub/sub inside the read or command that
    met the drop and re-subscribes every channel there, so no error reaches the
    subscriber, and a message published while it was disconnected was delivered to no
    one. ``on_reconnect`` runs once per reconnect, right after its connect (re-subscribe
    included) has succeeded, on every door that reconnects the pub/sub, so the subscriber
    can read back what it missed. An error it raises reaches the read or command that met
    the drop as it is, with the pub/sub connected and subscribed; it is never a failure
    the connection's retry re-tries. The first connect does not run it. The pub/sub's
    connections are kit connections (every kit pool's); on any other the first reconnect
    raises ``TypeError``.
    """

    def __init__(self, *args: Any, on_reconnect: Callable[[], None] | None = None, **kwargs: Any) -> None:
        """Build redis-py's async ``PubSub`` from ``args`` / ``kwargs``; ``on_reconnect`` runs after each reconnect."""
        super().__init__(*args, **kwargs)
        self._on_reconnect = on_reconnect

    async def on_connect(self, connection: Any) -> None:
        """Re-subscribe every channel on the reconnected ``connection``, then run ``on_reconnect`` unretried."""
        await super().on_connect(connection)
        if self._on_reconnect is not None:
            run_unretried(connection, self._on_reconnect)


class KitAsyncRedis(AsyncRedis):
    """redis-py's async client whose :meth:`pubsub` is a :class:`KitAsyncPubSub`.

    Every async client the kit builds is one.
    """

    def pubsub(self, *, on_reconnect: Callable[[], None] | None = None, **kwargs: Any) -> KitAsyncPubSub:
        """A :class:`KitAsyncPubSub` on this client's pool; ``kwargs`` as redis-py's ``pubsub``."""
        return KitAsyncPubSub(
            self.connection_pool, on_reconnect=on_reconnect, event_dispatcher=self._event_dispatcher, **kwargs
        )


def async_redis_from_url(url: str, *, single_connection_client: bool = False, **kwargs: Any) -> KitAsyncRedis:
    """An async Redis client for ``url`` whose pooled connections connect from an empty context.

    The same client ``Redis.from_url(url, **kwargs)`` builds, owning its pool, over a
    :class:`EmptyContextConnectionPool`, as a :class:`KitAsyncRedis`: ``single_connection_client``
    goes to the client, every other kwarg to the pool. The client always closes the pool
    it owns, so redis-py's deprecated ``auto_close_connection_pool`` is refused with a
    ``TypeError`` at the call.
    """
    if "auto_close_connection_pool" in kwargs:
        raise TypeError(
            "async_redis_from_url() does not take the deprecated auto_close_connection_pool: "
            "the client it builds always closes the pool it owns"
        )
    client = KitAsyncRedis(
        connection_pool=EmptyContextConnectionPool.from_url(url, **kwargs),
        single_connection_client=single_connection_client,
    )
    client.auto_close_connection_pool = True
    return client


class _RedisPooledClient[C](PooledClient[C]):
    """What both pooled Redis clients share: one client for every scope, and what a lost connection is."""

    def _per_scope(self, **kwargs) -> bool:
        # Its connections connect from an empty context.
        return False

    def _disconnection_exceptions(self) -> tuple[type[Exception], ...]:
        return RedisConnectionError, RedisTimeoutError

    def _is_disconnection_error(self, exc: BaseException) -> bool:
        """Whether ``exc`` says the connection is lost.

        A caller the full pool refused had none: it fails alone, and the pool's connections live on.
        """
        return super()._is_disconnection_error(exc) and not isinstance(exc, MaxConnectionsError)


class RedisClient(_RedisPooledClient[KitAsyncRedis]):
    """A pooled async Redis client keyed on its full connection configuration.

    One client per configuration per event loop — URL, decode mode, ``max_connections``,
    socket timeouts and retry options; ``env_prefix`` is a passenger that never splits a
    pool.
    """

    async def _create(self, **kwargs) -> KitAsyncRedis:
        _validate_kwargs(kwargs)
        return await async_redis_from_url(**redis_from_url_kwargs(kwargs)).initialize()

    async def _close(self, client: KitAsyncRedis):
        await client.aclose()


def blocking_read_settings[S: RedisConnectionSettingsBase](settings: S) -> S:
    """``settings`` with no socket timeout, for a connection that blocks on its reads.

    A blocking read is silent for as long as it blocks, which a socket timeout would take for a dead
    connection. It also pins its connection for that long, so open the client ``fresh``, off the shared pool.
    """
    return settings.model_copy(update={"socket_timeout": None})


class ReentrantPubSub(SyncPubSub):
    """redis-py's sync ``PubSub`` with a re-entrant command lock and a reconnect hook.

    A pub/sub command runs under the pubsub's lock. When its send fails, the connection's
    retry reconnects, and the connect callback re-subscribes every channel from the same
    thread while the lock is still held; on redis-py 5 that lock is not re-entrant, so the
    re-subscribe blocks forever. With a re-entrant lock the re-subscribe runs, then the
    failed command is sent again, as redis-py 6 and later do.

    ``on_reconnect`` runs once per reconnect, right after its connect has succeeded, and
    an error it raises reaches the read or command that met the drop as it is, as on
    :class:`KitAsyncPubSub`.
    """

    def __init__(self, *args: Any, on_reconnect: Callable[[], None] | None = None, **kwargs: Any) -> None:
        """Build redis-py's ``PubSub`` with ``args`` / ``kwargs``, on a re-entrant lock."""
        super().__init__(*args, **kwargs)
        self._lock = threading.RLock()
        self._on_reconnect = on_reconnect

    def on_connect(self, connection: Any) -> None:
        """Re-subscribe every channel on the reconnected ``connection``, then run ``on_reconnect`` unretried."""
        super().on_connect(connection)
        if self._on_reconnect is not None:
            run_unretried(connection, self._on_reconnect)


class KitSyncRedis(SyncRedis):
    """redis-py's sync client whose :meth:`pubsub` is a :class:`ReentrantPubSub`.

    Every sync client the kit builds is one, and so is the client of every sync door that
    takes the kit's connection options, so a pub/sub on the kit's retry reconnects.
    :meth:`from_url` builds it over a :class:`KitSyncConnectionPool`.
    """

    @classmethod
    def from_url(cls, url: str, *, single_connection_client: bool = False, **kwargs: Any) -> Self:
        """The client ``Redis.from_url(url, **kwargs)`` builds, owning its pool, over a kit sync pool.

        ``single_connection_client`` goes to the client, every other kwarg to the pool.
        """
        client = cls(
            connection_pool=KitSyncConnectionPool.from_url(url, **kwargs),
            single_connection_client=single_connection_client,
        )
        client.auto_close_connection_pool = True
        return client

    def pubsub(self, *, on_reconnect: Callable[[], None] | None = None, **kwargs: Any) -> ReentrantPubSub:
        """A :class:`ReentrantPubSub` on this client's pool; ``kwargs`` as redis-py's ``pubsub``."""
        return ReentrantPubSub(
            self.connection_pool, on_reconnect=on_reconnect, event_dispatcher=self._event_dispatcher, **kwargs
        )


class SyncRedisClient(_RedisPooledClient[KitSyncRedis]):
    """A pooled sync Redis client keyed on its full connection configuration.

    One client per configuration per event loop — URL, decode mode, ``max_connections``,
    socket timeouts and retry options; ``env_prefix`` is a passenger that never splits a
    pool.
    """

    async def _create(self, **kwargs) -> KitSyncRedis:
        _validate_kwargs(kwargs)
        return KitSyncRedis.from_url(**redis_from_url_kwargs(kwargs, sync=True))

    async def _close(self, client: KitSyncRedis):
        # Sync close can do network I/O to release pool connections — keep it
        # off the event loop.
        await asyncio.to_thread(client.close)


class _LoggedAsyncRetry(AsyncRetry):
    """redis-py's async ``Retry`` that logs a WARNING for every failure it retries.

    A server refusing the connection's credentials (redis-py's ``AuthenticationError``,
    raised by a refused ``AUTH`` or ``HELLO ... AUTH`` and by ``NOAUTH``) is raised at
    once after the caller's ``fail`` ran: the next attempt sends the same credentials,
    though redis-py files the error under the ``ConnectionError`` it retries. The
    caller's extra arguments and the arguments the loop gives ``fail`` are passed
    on unchanged, whatever the redis-py major.
    """

    __slots__ = ("_budget", "_label")

    def __init__(self, backoff: AbstractBackoff, retries: int, *, label: str) -> None:
        super().__init__(backoff, retries)
        self._label = label
        self._budget = retries

    async def call_with_retry(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, do: Callable[[], Awaitable[_T]], fail: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> _T:
        failures = 0

        async def logged_fail(error: BaseException, *rest: Any) -> None:
            nonlocal failures
            failures += 1
            await fail(error, *rest)
            if isinstance(error, AuthenticationError):
                raise error
            if failures <= self._budget:
                _log_retry(self._label, failures, self._budget, error, self._backoff.compute(failures))

        return await super().call_with_retry(do, logged_fail, *args, **kwargs)


class _LoggedSyncRetry(SyncRetry):
    """redis-py's sync ``Retry`` that logs a WARNING for every failure it retries.

    The same logging, refused-credentials raise and pass-through as
    :class:`_LoggedAsyncRetry`, with plain calls.
    """

    __slots__ = ("_budget", "_label")

    def __init__(self, backoff: AbstractBackoff, retries: int, *, label: str) -> None:
        super().__init__(backoff, retries)
        self._label = label
        self._budget = retries

    def call_with_retry(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, do: Callable[[], _T], fail: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> _T:
        failures = 0

        def logged_fail(error: BaseException, *rest: Any) -> None:
            nonlocal failures
            failures += 1
            fail(error, *rest)
            if isinstance(error, AuthenticationError):
                raise error
            if failures <= self._budget:
                _log_retry(self._label, failures, self._budget, error, self._backoff.compute(failures))

        return super().call_with_retry(do, logged_fail, *args, **kwargs)


def _log_retry(label: str, failures: int, budget: int, error: BaseException, delay: float) -> None:
    logger.warning(
        "Redis connection %s failed (attempt %d of %d): %s; retrying in %.3fs",
        label,
        failures,
        budget + 1,
        error,
        delay,
    )


def redis_connection_options(options: Mapping[str, Any], *, sync: bool = False, label: str) -> dict[str, Any]:
    """The redis-py connection behaviour kwargs (retry, retry_on_error, timeouts) for ``options``.

    ``options`` carries only the behaviour keys (``socket_timeout``,
    ``socket_connect_timeout``, ``retry_on_timeout``, ``retry_attempts``); any other key
    raises. No URL is read or validated, so a door that brings its own connection string
    uses it as it is. ``label`` names the connection in the retry's WARNINGs.

    - ``retry_attempts > 0``: the kit's logged retry with that many retries and the kit's
      exponential backoff, retrying redis-py's ``ConnectionError`` / ``TimeoutError`` and a
      raw ``OSError`` from the socket connect. A refused password (``AuthenticationError``)
      is raised at once, never retried.
    - ``retry_attempts == 0`` with ``retry_on_timeout``: the kit's logged retry with one
      retry and no backoff — the retry redis-py attaches itself in that case.
    - Otherwise no retry: redis-py's own single attempt.

    ``retry_attempts`` never reaches redis-py; a ``Retry`` is built per client because it
    is not serializable. On a kit connection the retry covers the whole connect — the
    socket open, the handshake and the connect callbacks — as well as the commands.
    """
    reject_unknown_connection_kwargs("Redis connection options", dict(options), _BEHAVIOUR_KWARGS)
    built: dict[str, Any] = {}
    for key in ("socket_timeout", "socket_connect_timeout"):
        if options.get(key) is not None:
            built[key] = options[key]
    retry_on_timeout = bool(options.get("retry_on_timeout", False))
    if retry_on_timeout:
        built["retry_on_timeout"] = True
    retry_cls = _LoggedSyncRetry if sync else _LoggedAsyncRetry
    retry_attempts = options.get("retry_attempts", 0)
    if retry_attempts > 0:
        backoff = ExponentialBackoff(cap=CONNECT_RETRY_BACKOFF_CAP_SECONDS, base=CONNECT_RETRY_BACKOFF_BASE_SECONDS)
        built["retry"] = retry_cls(backoff, retry_attempts, label=label)
        built["retry_on_error"] = [RedisConnectionError, RedisTimeoutError, OSError]
    elif retry_on_timeout:
        built["retry"] = retry_cls(NoBackoff(), 1, label=label)
    return built


def redis_from_url_kwargs(kwargs: Mapping[str, Any], *, sync: bool = False, label: str | None = None) -> dict[str, Any]:
    """The ``Redis.from_url`` kwargs for the kit's client kwargs, ``url`` included.

    Validates ``kwargs`` (a set URL, only the kit's connection kwargs) without changing
    the caller's mapping, drops the ``env_prefix`` passenger, keeps the identity kwargs
    and adds the behaviour kwargs of :func:`redis_connection_options`. The retry's
    WARNINGs name the connection by ``label`` when given, else by the store's URL
    setting (``<env_prefix>REDIS_URL``) when the kwargs carry ``env_prefix``, else by the
    URL's host, port and database with no credentials.

    The sync kwargs also carry ``connection_class``: :func:`kit_sync_connection_class`
    over the class redis-py's ``parse_url`` selects for the URL's scheme, so a
    ``Redis.from_url`` the kit does not call still builds connections that connect under
    the retry. ``parse_url`` raises ``ValueError`` for a scheme redis-py does not know.
    """
    source = dict(kwargs)
    _validate_kwargs(source)
    built = {key: source[key] for key in _IDENTITY_KWARGS if key in source}
    behaviour = {key: source[key] for key in _BEHAVIOUR_KWARGS if key in source}
    if label is None:
        label = f"{source['env_prefix']}REDIS_URL" if "env_prefix" in source else _url_label(source["url"])
    built.update(redis_connection_options(behaviour, sync=sync, label=label))
    if sync:
        built["connection_class"] = kit_sync_connection_class(
            parse_url(source["url"]).get("connection_class", SyncConnection)
        )
    return built


def _url_label(url: str) -> str:
    """The URL's ``host:port/db`` (or a unix socket's path), never its credentials."""
    parts = urlsplit(url)
    if parts.scheme == "unix":
        return parts.path
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port is not None else ""
    return f"{host}{port}{parts.path}"


# Typed seams over redis-py 7.x async client stubs.
#
# redis-py 7.x annotates command methods with the shared sync/async signature
# (``Awaitable[T] | T``), so ``await client.hgetall(...)`` fails type checking
# even though the async client always returns an awaitable at runtime. These
# helpers pin the async half of the hash commands, confining the required casts
# to one place; they add no runtime behavior beyond a plain function call.


def hgetall(client: AsyncRedis, key: str) -> Awaitable[dict[str, str]]:
    """``client.hgetall(key)`` pinned to the async client's true awaitable return.

    Decoded-responses shape: a field/value string map, ``{}`` for a missing key.
    """
    return cast("Awaitable[dict[str, str]]", client.hgetall(key))


def hset_mapping(client: AsyncRedis, key: str, mapping: Mapping[str, str]) -> Awaitable[int]:
    """``client.hset(key, mapping=mapping)`` pinned to the async client's true awaitable return.

    The count of newly added fields.
    """
    return cast("Awaitable[int]", client.hset(key, mapping=dict(mapping)))


def scan_iter(client: AsyncRedis, match: str) -> AsyncIterator[Any]:
    """``client.scan_iter(match=match)`` pinned to the async client's iterator."""
    return cast("AsyncIterator[Any]", client.scan_iter(match=match))


def glob_escape(segment: str) -> str:
    """``segment`` with the Redis glob metacharacters backslash-escaped, so a ``MATCH`` takes it literally."""
    for ch in ("\\", "*", "?", "[", "]"):
        segment = segment.replace(ch, "\\" + ch)
    return segment


def queue_window_count(pipe: AsyncPipeline, key: str, window_seconds: int) -> None:
    """Queue one count of a fixed window on ``pipe``, whose ``execute`` answers two results for it.

    The first is the count so far, the second whether this count fixed the window's end. In a
    ``transaction=True`` pipeline no counter is left without an end.
    """
    pipe.incr(key)
    # Only a counter with no end takes one, so the first count fixes the window.
    pipe.expire(key, window_seconds, nx=True)
