"""Pydantic-settings for the Connectors engine.

The engine config is de-mixed into three co-located settings, so a secret never
shares a class with plain feature config:

  * :class:`ConnectorCryptoSecrets` (``CONNECTORS_*``) — the two secrets the
    engine signs/encrypts with: the AES-GCM token KEK and the OAuth state-HMAC
    key.
  * :class:`ConnectorEngineConfig` (``CONNECTORS_*``) — non-secret engine knobs:
    the session/token-cache TTL cap and the OAuth redirect-URI allow-list.
  * :class:`ConnectorStoreSettings` (``CONNECTOR_STORE_*``) — the token-store
    backend, composing the kit Redis connection settings plus the connector key
    prefix. The durable Postgres connection is the skeleton component's bound
    database, resolved through the central registry.

Alongside the engine, :class:`ConnectorAdapterSettings` (``CONNECTORS_*``) carries
the wire-format contract between the outbound MCP adapter and the connector-
launched servers — the ``_meta`` token key and the structured-error prefix.

Provider-specific credentials/endpoints (an oauth connector's client id/secret)
are NOT here — each connector is a manifest descriptor, and its credentials are
supplied through the env vars named by the descriptor's ``client_id_env`` and
``client_secret_env``.
"""

from __future__ import annotations

import base64
from datetime import timedelta

from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict
from tai42_contract.access_control.identity import ReadinessTarget
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import component_store_configured, component_store_settings
from tai42_kit.settings import KeyMaterial, TaiBaseSettings, settings_cache

from tai42_skeleton.db import SKELETON_COMPONENT

_KEK_BYTE_LENGTH = 32
_STATE_HMAC_MIN_BYTE_LENGTH = 32


def _validate_b64_key(value: str | None, *, env_var: str, min_bytes: int, exact: bool = False) -> str | None:
    """Validate a base64 secret's decoded length, or raise.

    ``exact`` requires exactly ``min_bytes``; otherwise at least ``min_bytes``.
    Empty/unset returns None so the catalog endpoint can render before the
    secret is provisioned; encrypt/sign call sites must require it then.
    """
    if value is None or value == "":
        return None
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, base64.binascii.Error) as exc:  # type: ignore[attr-defined]
        raise ValueError(f"{env_var} is not valid base64") from exc
    if exact and len(decoded) != min_bytes:
        raise ValueError(f"{env_var} must decode to exactly {min_bytes} bytes (got {len(decoded)})")
    if not exact and len(decoded) < min_bytes:
        raise ValueError(f"{env_var} must decode to at least {min_bytes} bytes (got {len(decoded)})")
    return value


def _split_key_list(value: str | None) -> list[str]:
    """Split a comma-separated base64 key list into its entries, dropping blanks and surrounding whitespace.

    An unset/empty value yields no keys.
    """
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _require_key_bytes(value: str | None, *, env_var: str, what: str) -> bytes:
    """Decode a required base64 secret to bytes, raising loudly if unset."""
    if not value:
        raise RuntimeError(
            f"Connectors {what} is not configured: set the {env_var} env var "
            f"(base64-encoded random bytes). Generate one with: "
            f"python -c 'import secrets, base64; "
            f"print(base64.b64encode(secrets.token_bytes(32)).decode())'"
        )
    return base64.b64decode(value, validate=True)


# -- Secrets -----------------------------------------------------------------


class ConnectorCryptoSecrets(TaiBaseSettings):
    """The engine's two secrets: the token-blob KEK and the OAuth state-HMAC key.

    Both are ``None`` until provisioned; the ``require_*`` accessors raise at the
    encrypt/sign call site when a secret is actually needed.
    """

    model_config = SettingsConfigDict(env_prefix="CONNECTORS_")

    kek: KeyMaterial | None = Field(
        default=None,
        description=(
            "Base64-encoded 32-byte key that encrypts stored connector tokens; required before any token is stored. "
            "Never part of a settings profile."
        ),
    )

    kek_previous: KeyMaterial | None = Field(
        default=None,
        description=(
            "Comma-separated base64 32-byte keys that tokens may still be encrypted under while a key rotation "
            "completes, used only to decrypt; empty when no rotation is under way."
        ),
    )

    state_hmac_key: KeyMaterial | None = Field(
        default=None,
        description=(
            "Base64-encoded key of at least 32 bytes that signs the OAuth state parameter; required before a Connect "
            "flow starts. Never part of a settings profile."
        ),
    )

    # NB: base64/length validation is deferred to require_*_bytes (below), NOT a
    # pydantic field/model validator. A validator failure captures the raw key as
    # the error's ``input`` — exposed via ``ValidationError.errors()`` and the
    # traceback even with ``hide_input_in_errors`` — which would defeat SecretStr.
    # Validating at the use site keeps the plaintext out of pydantic entirely; the
    # raises there carry only the env-var name + expected length.

    def require_kek_bytes(self) -> bytes:
        """Return the decoded KEK, or raise (value-free) if unset/malformed."""
        kek = self.kek.get_secret_value() if self.kek is not None else None
        _validate_b64_key(kek, env_var="CONNECTORS_KEK", min_bytes=_KEK_BYTE_LENGTH, exact=True)
        return _require_key_bytes(kek, env_var="CONNECTORS_KEK", what="encryption KEK")

    def require_decrypt_ring_bytes(self) -> list[bytes]:
        """Return the decrypt key ring: the current KEK first, then each distinct previous KEK.

        Previous keys come from ``CONNECTORS_KEK_PREVIOUS`` (a comma-separated
        base64 list). Raises (value-free) when the current KEK is unset/malformed or any previous
        entry is not valid base64 of exactly 32 bytes. Duplicate keys (a previous entry
        equal to the current key or to another previous entry) are collapsed so a blob
        is never tried against the same key twice.
        """
        ring: list[bytes] = [self.require_kek_bytes()]
        previous = self.kek_previous.get_secret_value() if self.kek_previous is not None else None
        for entry in _split_key_list(previous):
            _validate_b64_key(entry, env_var="CONNECTORS_KEK_PREVIOUS", min_bytes=_KEK_BYTE_LENGTH, exact=True)
            key = base64.b64decode(entry, validate=True)
            if key not in ring:
                ring.append(key)
        return ring

    def require_state_hmac_key_bytes(self) -> bytes:
        """Return the decoded state-HMAC key, or raise (value-free) if unset/malformed."""
        hmac_key = self.state_hmac_key.get_secret_value() if self.state_hmac_key is not None else None
        _validate_b64_key(hmac_key, env_var="CONNECTORS_STATE_HMAC_KEY", min_bytes=_STATE_HMAC_MIN_BYTE_LENGTH)
        return _require_key_bytes(hmac_key, env_var="CONNECTORS_STATE_HMAC_KEY", what="state HMAC key")


@settings_cache
def connector_crypto_secrets() -> ConnectorCryptoSecrets:
    """Return the cached connector crypto secrets."""
    return ConnectorCryptoSecrets()


# -- Engine config -----------------------------------------------------------


class ConnectorEngineConfig(TaiBaseSettings):
    """Non-secret engine knobs.

    The session-TTL cap, the redirect-URI allow-list, the optional OAuth-bridge origin, the client
    name an authorization server shows, and whether the client-identity document is offered.
    """

    model_config = SettingsConfigDict(env_prefix="CONNECTORS_")

    max_session_ttl: timedelta = Field(
        default=timedelta(days=180),
        description=(
            "How long a connector session lives without being used or refreshed, in seconds or as an ISO-8601 "
            "duration; each use restarts it."
        ),
    )

    redirect_uri_allowlist: str = Field(
        default="",
        description=(
            "Comma-separated origins (scheme://host[:port]) allowed as OAuth redirect origins; empty refuses every "
            "Connect flow."
        ),
    )

    oauth_bridge_url: str | None = Field(
        default=None,
        description=(
            "Origin (scheme://host[:port]) of a shared OAuth bridge the provider redirects to, which sends the code "
            "back to this deployment; it must also be in the redirect allowlist. Empty redirects straight to this "
            "deployment."
        ),
    )

    client_name: str = Field(
        default="Tai", description="Name an authorization server shows on its consent screen for this platform."
    )

    client_id_document: bool = Field(
        default=True,
        description=(
            "Whether this platform offers its client-identity document to authorization servers that support it; turn "
            "off when those servers cannot reach the deployment."
        ),
    )

    @field_validator("max_session_ttl", mode="before")
    @classmethod
    def _coerce_max_session_ttl(cls, value: object) -> object:
        # pydantic's timedelta parser rejects a bare digit string; coerce it
        # to seconds. ISO-8601 / numeric / timedelta inputs pass through.
        if isinstance(value, str) and value.strip().lstrip("+").isdigit():
            return timedelta(seconds=int(value.strip()))
        return value

    @field_validator("max_session_ttl")
    @classmethod
    def _validate_max_session_ttl(cls, value: timedelta) -> timedelta:
        if value.total_seconds() <= 0:
            raise ValueError(
                "CONNECTORS_MAX_SESSION_TTL must be a positive duration "
                "(seconds as an integer, e.g. 15552000, or an ISO-8601 string)"
            )
        return value

    @property
    def redirect_uri_allowlist_origins(self) -> list[str]:
        """The allow-listed redirect origins, trimmed and stripped of trailing slashes."""
        return [item.strip().rstrip("/") for item in self.redirect_uri_allowlist.split(",") if item.strip()]


@settings_cache
def connector_engine_config() -> ConnectorEngineConfig:
    """Return the cached connector engine config."""
    return ConnectorEngineConfig()


# -- Token-store backend -----------------------------------------------------


class ConnectorStoreRedisSettings(RedisConnectionSettings):
    """``CONNECTOR_STORE_*`` redis connection for the token cache + lock.

    A dedicated namespace, kept separate from the access-control / app redis.
    Token blobs / lock tokens are raw bytes, so ``decode_responses`` is False.
    """

    model_config = SettingsConfigDict(env_prefix="CONNECTOR_STORE_")

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the connector token cache, locks and Connect sign-in state; unset falls back to "
            "TAI_DEFAULT_REDIS_URL. Connect needs one of them; without Redis, token reads fall back to Postgres and "
            "the locks and refresh cooldown are skipped, each with a warning."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the connector Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when unset."
        ),
    )
    decode_responses: bool = Field(
        default=False,
        description="Whether connector Redis replies are decoded to text; tokens are raw bytes, so keep it false.",
    )

    socket_connect_timeout: float | None = Field(
        default=5, gt=0, description="Seconds a connect to the connector Redis may take before the operation fails."
    )
    socket_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds one connector Redis command may wait for its reply before the operation fails.",
    )


class ConnectorStoreSettings(TaiBaseSettings):
    """Token-store backend: the composed kit Redis connection settings plus the connector key prefix.

    The durable Postgres connection is the skeleton component's bound database,
    resolved through the central registry.
    """

    model_config = SettingsConfigDict(env_prefix="CONNECTOR_STORE_")

    # Infra: the redis cache/lock connection is composed from the kit (a field,
    # not a base), so the store config declares no connection fields of its own.
    redis: ConnectorStoreRedisSettings = Field(default_factory=ConnectorStoreRedisSettings)

    key_prefix: str = Field(default="connectors:", description="Prefix of every Redis key the connector store writes.")


@settings_cache
def connector_store_settings() -> ConnectorStoreSettings:
    """Return the cached connector store settings."""
    return ConnectorStoreSettings()


# -- Adapter wire-format contract --------------------------------------------


class ConnectorAdapterSettings(TaiBaseSettings):
    """Wire-format contract between the outbound MCP adapter and the connector-launched MCP servers.

    Carries the JSON-RPC ``_meta`` key the adapter writes the per-call access
    token into, and the prefix those servers stamp on structured ``ToolError``
    payloads. Both are read lazily by ``token_injection``, so an env override
    (``CONNECTORS_META_TOKEN_KEY`` / ``CONNECTORS_ERROR_PREFIX``) takes effect as
    long as it is set before first use. The adapter and the launched server must
    agree on both values, or a managed call fails to inject the token / parse the
    error payload.
    """

    model_config = SettingsConfigDict(env_prefix="CONNECTORS_")

    meta_token_key: str = Field(
        default="tai_hub.access_token",
        description=(
            "JSON-RPC _meta key that carries the access token to a connector-launched MCP server; the server must read "
            "the same key."
        ),
    )
    error_prefix: str = Field(
        default="tai-hub-err:",
        description=(
            "Prefix a connector-launched MCP server puts on a structured tool error; the server must use the same "
            "prefix."
        ),
    )


@settings_cache
def connector_adapter_settings() -> ConnectorAdapterSettings:
    """Return the cached connector adapter settings."""
    return ConnectorAdapterSettings()


def readiness_targets() -> list[ReadinessTarget]:
    """The connector store's database when it is configured, plus its Redis cache when a URL resolves.

    A Postgres-only deployment readies on the database row alone rather than failing on a
    Redis it never wired.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    targets = [ReadinessTarget("connectors", PostgresClient, component_store_settings(SKELETON_COMPONENT))]
    redis = connector_store_settings().redis
    if redis.redis_url:
        targets.append(ReadinessTarget("connectors", RedisClient, redis))
    return targets
