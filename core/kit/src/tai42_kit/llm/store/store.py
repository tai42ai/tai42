"""Key-value store creation for the LLM runtime across the supported providers."""

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast

from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore

from tai42_kit.clients.settings import PostgresConnectionSettings, RedisConnectionSettings
from tai42_kit.llm.settings import llm_store_connection_options
from tai42_kit.settings import NotConfiguredError, not_configured_message

if TYPE_CHECKING:
    from psycopg import AsyncConnection
    from psycopg.rows import DictRow

logger = logging.getLogger(__name__)

CleanupFn = Callable[[], Awaitable[None]]
Resource = Any


async def _create_memory_store(store_kwargs: dict[str, Any]) -> tuple[Resource, CleanupFn]:
    store = InMemoryStore(**store_kwargs)

    async def close_memory():
        pass

    return store, close_memory


async def _create_sqlite_store(conn_string: str | None, store_kwargs: dict[str, Any]) -> tuple[Resource, CleanupFn]:
    # WARNING: SQLITE CONCURRENCY
    # Uses a single shared connection. NOT for production/high-load.
    # Testing/Dev use only.

    if conn_string is None:
        raise ValueError("sqlite store provider requires a conn_string")

    import aiosqlite  # pyright: ignore[reportMissingImports]
    from langgraph.store.sqlite import AsyncSqliteStore  # pyright: ignore[reportMissingImports]

    conn = await aiosqlite.connect(conn_string)
    try:
        store = AsyncSqliteStore(conn, **store_kwargs)
        await store.setup()
    except BaseException:
        # setup failed: close the connection we just opened so it is
        # not leaked (no cleanup fn is returned on this path).
        await conn.close()
        raise

    async def close_sqlite():
        await conn.close()

    return store, close_sqlite


async def _create_postgres_store(conn_string: str | None, store_kwargs: dict[str, Any]) -> tuple[Resource, CleanupFn]:
    from langgraph.store.postgres import AsyncPostgresStore  # pyright: ignore[reportMissingImports]

    from tai42_kit.clients.impl.postgres import open_dedicated_pool
    from tai42_kit.llm._langgraph_postgres import LANGGRAPH_CONNECTION_KWARGS, serialised_setup

    # An unset conn string means the base Postgres namespace: its DSN builder raises a named
    # error if that identity is also unset, and its deployment sizes size this pool.
    # A set conn string is the whole identity; its retry is the store's own namespace.
    connection_kwargs = dict(LANGGRAPH_CONNECTION_KWARGS)
    if conn_string is None:
        pool = await open_dedicated_pool(
            PostgresConnectionSettings(), role="langgraph-store", connection_kwargs=connection_kwargs
        )
    else:
        pool = await open_dedicated_pool(
            conn_string,
            role="langgraph-store",
            connection_kwargs=connection_kwargs,
            options=llm_store_connection_options(),
        )
    try:
        # Temp connection for setup. The pool's per-connection kwargs set
        # row_factory=dict_row, so every checkout yields dict rows; the shared pool
        # type is row-agnostic, so narrow it to the dict-row connection the store needs.
        async with pool.connection() as conn, serialised_setup(conn, "store_migrations"):
            temp_store = AsyncPostgresStore(cast("AsyncConnection[DictRow]", conn), **store_kwargs)
            await temp_store.setup()
    except BaseException:
        # setup failed: close the pool so its connections are not
        # leaked (no cleanup fn is returned on this path).
        await pool.close()
        raise

    async def close_postgres():
        await pool.close()

    return pool, close_postgres


async def _create_redis_store(conn_string: str | None, store_kwargs: dict[str, Any]) -> tuple[Resource, CleanupFn]:
    kwargs: dict[str, Any]
    label: str | None
    if conn_string is None:
        # An unset conn string means the base Redis namespace, its retry and timeouts included.
        kwargs = {**RedisConnectionSettings().client_kwargs(), "decode_responses": False}
        label = None
    else:
        # The conn string is the whole identity; the behaviour is the store's own namespace.
        kwargs = {"url": conn_string, "decode_responses": False, **llm_store_connection_options().connection_options()}
        label = "LLM_PROVIDER_STORE_CONN_STRING"
    if kwargs["url"] is None:
        raise NotConfiguredError(not_configured_message("the Redis store", "REDIS_URL", "TAI_DEFAULT_REDIS_URL"))

    from langgraph.store.redis import AsyncRedisStore

    from tai42_kit.clients.impl.redis import async_redis_from_url, redis_from_url_kwargs

    # The client is injected, never left to the store: the kit resolved the
    # URL, so the kit owns the connection. The checkpoint saver needs that
    # rule for correctness — a saver that owns its client clears the redisvl
    # search indexes' client reference on teardown, and a later index call
    # then re-resolves from a BARE ``REDIS_URL`` env var. The store's teardown
    # clears no such reference, so here the rule is uniformity across the two
    # langgraph-redis backends (and insurance against an open-ended version
    # floor), not a live defect. ``connection_args`` is deliberately not
    # passed: the store consults it only while building a client of its own.
    client = async_redis_from_url(**redis_from_url_kwargs(kwargs, label=label))
    store = AsyncRedisStore(redis_client=client, **store_kwargs)

    async def close_redis():
        # Ownership is explicit and one-way: the kit built the client, so the
        # kit closes it. The store's teardown runs first — it cancels the
        # batched-writer task and never touches an injected client, so there
        # is no double-close — and the client closes even if it raises.
        try:
            await store.__aexit__(None, None, None)
        finally:
            await client.aclose()

    try:
        try:
            await store.setup()
        except Exception as e:
            # setup() is idempotent; only the benign "index already exists"
            # race is safe to ignore — any other setup failure must surface.
            if "index already exists" not in str(e).lower():
                raise
            logger.debug("Redis store setup already applied; ignoring: %s", e)
    except BaseException:
        # setup failed (or was cancelled): run the same cleanup path so the
        # store's background task and the client are not leaked. No cleanup
        # fn is returned here.
        await close_redis()
        raise

    return store, close_redis


async def create_store_resource(provider: str, conn_string: str | None = None, **kwargs) -> tuple[Resource, CleanupFn]:
    """Creates a long-lived connection resource for the Store.

    A ``None`` conn string falls back per provider to the base connection
    namespace: ``redis`` to the base Redis URL (``REDIS_URL`` /
    ``TAI_DEFAULT_REDIS_URL``), ``postgres`` to the base Postgres DSN (``PG_*``).
    ``sqlite`` requires an explicit path; ``memory`` needs none.

    ARCHITECTURAL NOTES:
        Resources are cached indefinitely (no LRU) as this is a single-deployment instance.
    """
    store_kwargs = {k: v for k, v in kwargs.items() if v is not None}

    match provider:
        case "memory":
            return await _create_memory_store(store_kwargs)
        case "sqlite":
            return await _create_sqlite_store(conn_string, store_kwargs)
        case "postgres":
            return await _create_postgres_store(conn_string, store_kwargs)
        case "redis":
            return await _create_redis_store(conn_string, store_kwargs)
        case _:
            raise ValueError(f"Unsupported store provider: {provider}")


def get_store_from_resource(provider: str, resource: Resource, **kwargs) -> BaseStore:
    """Build the store for ``provider`` from an already-open ``resource``, passing ``kwargs`` to the store."""
    match provider:
        case "memory" | "sqlite" | "redis":
            return resource
        case "postgres":
            # TTL: kwargs (including 'ttl') flow to the store, so rows are marked
            # with an expiration in Postgres. The TTL sweeper is not started here
            # (this is a transient object) — expired-row cleanup runs out of band
            # (e.g. pg_cron or a worker running `DELETE FROM store WHERE expire_at < NOW()`).
            from langgraph.store.postgres import AsyncPostgresStore  # pyright: ignore[reportMissingImports]

            return AsyncPostgresStore(resource, **kwargs)
        case _:
            raise ValueError(f"Unknown provider {provider}")
