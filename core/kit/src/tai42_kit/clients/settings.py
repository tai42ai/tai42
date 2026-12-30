"""Client connection settings.

``ClientSettings`` is the base a client's settings subclass extends, returning the
kwargs its ``PooledClient._create`` needs via ``client_kwargs()`` — the
JSON-serializable connection identity the facade keys its per-loop pool on.
A feature subclasses one of the concrete settings with its own ``env_prefix``
(and any feature fields), then gets a client via ``client_ctx(RedisClient, settings)``.
"""

import math
from collections.abc import Mapping
from typing import Any, ClassVar, Self
from urllib.parse import quote

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import SettingsConfigDict

from tai42_kit.settings import DefaultNamespaceMixin, TaiBaseSettings, require, settings_cache


class ClientSettings(DefaultNamespaceMixin, TaiBaseSettings):
    """Base a client's settings subclass extends to supply connection kwargs via ``client_kwargs()``."""

    # Abstract base — claims no env vars of its own; excluded from the settings
    # registry. Own-attribute flag, so concrete product subclasses still register.
    # The default-namespace mixin is first in the MRO so its
    # ``settings_customise_sources`` wins; it lives here rather than on
    # ``TaiBaseSettings`` so the ``TAI_DEFAULT_*`` fallback never leaks into
    # unrelated settings groups.
    registry_exclude: ClassVar[bool] = True

    def client_kwargs(self) -> dict[str, Any]:
        """Connection kwargs passed to the client's ``_create`` / ``current``."""
        raise NotImplementedError


class RedisConnectionOptions(TaiBaseSettings):
    """Redis connection behaviour options, with no connection identity.

    The base of :class:`RedisConnectionSettings`, and of a door's own namespace when the
    door brings its own connection string and takes only its behaviour from settings.
    """

    # Behaviour-only base — a door subclasses it under its own prefix; excluded here so
    # the unprefixed base is not a bogus group.
    registry_exclude: ClassVar[bool] = True

    # Resilience is opt-in: with none of these set, a connection behaves as redis-py's own
    # no-timeout, no-retry default.
    socket_timeout: float | None = Field(
        default=None,
        description=(
            "Seconds a Redis command, blocking commands included, may wait on the socket before it fails; "
            "empty waits without limit."
        ),
    )
    socket_connect_timeout: float | None = Field(
        default=None,
        gt=0,
        description="Seconds the initial Redis connect may take before it fails; empty uses the client's default.",
    )
    retry_on_timeout: bool = Field(
        default=False,
        description="Whether a Redis command that times out is retried; with no retry attempts set, once.",
    )
    retry_attempts: int = Field(
        default=0,
        description=(
            "Retries after a first Redis connection or timeout failure, with exponential backoff and a warning "
            "per retry; 0 turns retries off. A refused password fails at once."
        ),
    )

    def connection_options(self) -> dict[str, Any]:
        """The behaviour knobs that are set, in the kwarg form ``redis_connection_options`` takes."""
        options: dict[str, Any] = {}
        if self.socket_timeout is not None:
            options["socket_timeout"] = self.socket_timeout
        if self.socket_connect_timeout is not None:
            options["socket_connect_timeout"] = self.socket_connect_timeout
        if self.retry_on_timeout:
            options["retry_on_timeout"] = True
        if self.retry_attempts > 0:
            options["retry_attempts"] = self.retry_attempts
        return options


class RedisConnectionSettingsBase(ClientSettings, RedisConnectionOptions):
    """Redis connection identity and behaviour, with no decode mode.

    The base of :class:`RedisConnectionSettings`, and of a component's own connection
    when its code fixes the decode mode at each connection: ``client_kwargs`` then
    carries no ``decode_responses``, and every caller adds the one its code reads.
    """

    # Base with unprefixed field names — a product subclasses it with its own
    # ``env_prefix``; excluded here so the unprefixed base is not a bogus group.
    registry_exclude: ClassVar[bool] = True

    # Connection-identity fields fall back to the shared ``TAI_DEFAULT_*``
    # namespace when this store's own namespace leaves them unset. Only identity
    # is mapped — behavior knobs (timeouts, retries, pool bounds, the decode mode)
    # stay per-store.
    tai_default_fields: ClassVar[Mapping[str, str]] = {
        "redis_url": "redis_url",
        "redis_max_connections": "redis_max_connections",
    }

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis connection URL, for example redis://host:6379/0; unset falls back to TAI_DEFAULT_REDIS_URL, and "
            "with neither set Redis is not configured."
        ),
    )
    redis_max_connections: int | None = Field(
        default=None,
        description=(
            "Most open connections in the Redis connection pool; unset falls back to "
            "TAI_DEFAULT_REDIS_MAX_CONNECTIONS, and with neither set there is no limit."
        ),
    )

    def client_kwargs(self) -> dict[str, Any]:
        """Connection kwargs for the pooled client — JSON-serializable only.

        Every option in these kwargs is part of the pool identity: the URL, the decode
        mode, ``max_connections``, the socket timeouts and the retry options together
        select one pooled client per loop. For redis-py the connection options are the
        client's contract, so two components resolving to the same URL with different
        options get two clients by design — never a conflict. Every value must be
        JSON-serializable: ``retry_attempts`` travels as an int and the kit's materialiser
        (``redis_from_url_kwargs``) turns it into a ``Retry`` object at construction time.

        ``env_prefix`` names this store's component (so the client can name its own env
        var when ``redis_url`` is unset) and is a passenger, not identity — it never
        splits a pool. No decode mode is carried here; the caller adds it.
        """
        return {
            "url": self.redis_url,
            "max_connections": self.redis_max_connections,
            "env_prefix": self.model_config.get("env_prefix") or "",
            **self.connection_options(),
        }


class RedisConnectionSettings(RedisConnectionSettingsBase):
    """Base Redis connection settings with unprefixed field names for a store to subclass with its own prefix.

    The decode mode is a setting of the store (``<PREFIX>DECODE_RESPONSES``, default on).
    """

    registry_exclude: ClassVar[bool] = True

    decode_responses: bool = Field(
        default=True,
        description="Whether Redis replies are decoded to text; false returns raw bytes.",
    )

    def client_kwargs(self) -> dict[str, Any]:
        """The base connection kwargs plus this store's ``decode_responses``."""
        return {**super().client_kwargs(), "decode_responses": self.decode_responses}


class PostgresConnectionOptions(TaiBaseSettings):
    """Postgres connection behaviour options, with no connection identity.

    The base of :class:`PostgresConnectionSettings`, and of a door's own namespace when
    the door brings its own DSN and takes only its behaviour from settings.
    """

    # Behaviour-only base — a door subclasses it under its own prefix; excluded here so
    # the unprefixed base is not a bogus group.
    registry_exclude: ClassVar[bool] = True

    pg_retry_attempts: int = Field(
        default=0,
        ge=0,
        description=(
            "Retries of a failed Postgres connection attempt, with exponential backoff and a warning per retry; "
            "a statement is never re-run. 0 makes a single attempt."
        ),
    )


class PostgresConnectionSettings(ClientSettings, PostgresConnectionOptions):
    """Base Postgres connection settings loaded under a database's ``TAI_DATABASE_<NAME>_`` prefix."""

    # Base with unprefixed field names — the registry loads it under a database's
    # ``TAI_DATABASE_<NAME>_`` prefix; excluded here so the unprefixed base is not
    # a bogus group.
    registry_exclude: ClassVar[bool] = True

    # An unset host or password raises a named error at DSN construction, never a silent
    # localhost or passwordless connection.
    pg_host: str | None = Field(
        default=None,
        description="Postgres server host name or address; empty means this database is not configured.",
    )
    pg_port: int = Field(default=5432, description="Postgres server port.")
    pg_db: str = Field(default="postgres", description="Name of the Postgres database to connect to.")
    pg_user: str = Field(default="postgres", description="Postgres user to connect as.")
    pg_password: SecretStr | None = Field(
        default=None,
        description="Password of the Postgres user; required once the host is set.",
    )
    pg_min_connections: int = Field(
        default=2,
        ge=0,
        description="Connections the Postgres pool keeps open at least; never above PG_MAX_CONNECTIONS.",
    )
    pg_max_connections: int = Field(default=10, ge=1, description="Most connections the Postgres pool opens.")
    pg_connect_timeout: int = Field(
        default=10,
        gt=0,
        description="Seconds one Postgres connection may take to establish, TLS handshake included.",
    )
    pg_statement_timeout_seconds: float = Field(
        default=60,
        gt=0,
        description="Seconds one SQL statement may run on the server before Postgres cancels it.",
    )

    @model_validator(mode="after")
    def _min_connections_within_max(self) -> Self:
        if self.pg_min_connections > self.pg_max_connections:
            prefix = self.model_config.get("env_prefix") or ""
            raise ValueError(
                f"{prefix}PG_MIN_CONNECTIONS ({self.pg_min_connections}) must not exceed "
                f"{prefix}PG_MAX_CONNECTIONS ({self.pg_max_connections})"
            )
        return self

    @property
    def pg_dsn(self) -> str:
        """Build the libpq DSN from the connection fields; a missing host or password raises a named error."""
        # None must never reach connection building unnoticed: a missing host or
        # password raises a named error telling the operator which env var to set,
        # rather than an AttributeError on None.get_secret_value() or a bare
        # TypeError at the ``":" in host`` check.
        prefix = self.model_config.get("env_prefix") or ""
        pg_host = require(self.pg_host, "the Postgres connection", f"{prefix}PG_HOST")
        pg_password = require(self.pg_password, "the Postgres connection", f"{prefix}PG_PASSWORD")
        # Percent-encode every user-controlled component so reserved characters
        # can't break the URL or reroute the host:
        #  - credentials (@ / : # ?) in a generated password/user,
        #  - the db name, which is a single path segment (a '/' or '?' in it
        #    would otherwise start a new path/query),
        # and bracket an IPv6 host so its colons aren't read as the port
        # separator (``[::1]:5432`` rather than ``::1:5432``).
        user = quote(self.pg_user, safe="")
        password = quote(pg_password.get_secret_value(), safe="")
        db = quote(self.pg_db, safe="")
        host = pg_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        # Two libpq conninfo params carried in the DSN's query string: the
        # connect-phase timeout and a session ``statement_timeout`` (whole ms).
        # ``options`` is percent-encoded with the same ``quote(safe="")``
        # discipline as the credentials so its space and ``=`` survive as
        # ``%20`` / ``%3D`` rather than breaking the query.
        # Round UP to whole ms: a positive sub-millisecond value must never floor to
        # ``statement_timeout=0``, which Postgres reads as DISABLED (unbounded) — the
        # opposite of a configured bound. ``ceil`` keeps any value > 0 at >= 1 ms and
        # is exact for whole-ms values (60 -> 60000, 1.5 -> 1500).
        statement_timeout_ms = math.ceil(self.pg_statement_timeout_seconds * 1000)
        options = quote(f"-c statement_timeout={statement_timeout_ms}", safe="")
        query = f"connect_timeout={self.pg_connect_timeout}&options={options}"
        return f"postgresql://{user}:{password}@{host}:{self.pg_port}/{db}?{query}"

    def client_kwargs(self) -> dict[str, Any]:
        """Connection kwargs for the pooled client — JSON-serializable only.

        One pool per DSN per loop. ``min_size``/``max_size`` and ``retry_attempts`` are
        this database's deployment build options, read when the pool is built; a second
        settings prefix resolving to the same DSN with different values raises rather than
        forking a second pool. ``env_prefix`` rides along (not identity) so the client can
        derive the owning component for the pool name.
        """
        return {
            "dsn": self.pg_dsn,
            "min_size": self.pg_min_connections,
            "max_size": self.pg_max_connections,
            "retry_attempts": self.pg_retry_attempts,
            "env_prefix": self.model_config.get("env_prefix") or "",
        }


class MCPClientSettings(TaiBaseSettings):
    """Timeouts and connection reuse governing MCP clients.

    These are behavior, not connection identity, so they are deliberately NOT
    part of any pooled-client key — tuning one must not split the pool.
    """

    model_config = SettingsConfigDict(env_prefix="MCP_CLIENT_")

    # The connect budget is held inside the pooled creation lock, so it also bounds how long a
    # connect stall can queue same-config callers.
    connect_timeout_seconds: float = Field(
        default=30,
        gt=0,
        description="Seconds allowed to connect to and initialize one remote MCP server.",
    )
    call_timeout_seconds: float = Field(
        default=300,
        gt=0,
        description=(
            "Seconds a tool call made through the kit's LangChain helper may take on a remote MCP server before it "
            "fails; it limits no other tool call."
        ),
    )
    keepalive_expiry_seconds: float = Field(
        default=30,
        gt=0,
        description="Seconds an idle connection to a remote MCP server is kept open for reuse.",
    )


@settings_cache
def mcp_client_settings() -> MCPClientSettings:
    """Return the process-wide :class:`MCPClientSettings`, cached after first load."""
    return MCPClientSettings()
