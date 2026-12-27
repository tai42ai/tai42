"""Connection-settings composed by the pooled clients: the pool-key kwargs are
JSON-serializable and carry only the connection identity."""

import json
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from pydantic import SecretStr, ValidationError
from pydantic_settings import SettingsConfigDict

from tai42_kit.clients.impl.redis import blocking_read_settings
from tai42_kit.clients.settings import (
    PostgresConnectionOptions,
    PostgresConnectionSettings,
    RedisConnectionOptions,
    RedisConnectionSettings,
    RedisConnectionSettingsBase,
)
from tai42_kit.settings import NotConfiguredError


class TestRedisConnectionSettingsBase:
    def test_its_kwargs_are_the_url_pool_size_prefix_and_options(self):
        assert RedisConnectionSettingsBase(redis_url="redis://x", retry_attempts=2).client_kwargs() == {
            "url": "redis://x",
            "max_connections": None,
            "env_prefix": "",
            "retry_attempts": 2,
        }

    def test_a_store_reads_its_decode_mode_from_its_own_prefix(self, monkeypatch):
        class StoreSettings(RedisConnectionSettings):
            model_config = SettingsConfigDict(env_prefix="MYSTORE_")

        monkeypatch.setenv("MYSTORE_DECODE_RESPONSES", "false")
        assert StoreSettings(redis_url="redis://x").client_kwargs()["decode_responses"] is False


class TestRedisConnectionSettings:
    def test_redis_url_defaults_to_none(self):
        # No hidden localhost: an unconfigured store has no URL until env sets it.
        assert RedisConnectionSettings().redis_url is None

    def test_minimal_kwargs_are_serializable(self):
        kwargs = RedisConnectionSettings(redis_url="redis://localhost:6379/0").client_kwargs()
        # ``env_prefix`` rides along (empty for the base) so the client can name
        # this store's own env var when the URL is unset.
        assert kwargs == {
            "url": "redis://localhost:6379/0",
            "max_connections": None,
            "decode_responses": True,
            "env_prefix": "",
        }
        json.dumps(kwargs)  # pool key must serialize

    def test_env_prefix_rides_in_client_kwargs(self):
        # A subclass with its own namespace threads its prefix through, so an
        # unresolved URL names the store-specific env var.
        class StoreSettings(RedisConnectionSettings):
            model_config = SettingsConfigDict(env_prefix="MYSTORE_")

        assert StoreSettings(redis_url="redis://x").client_kwargs()["env_prefix"] == "MYSTORE_"

    def test_resilience_fields_are_opt_in(self):
        base = RedisConnectionSettings(redis_url="redis://x").client_kwargs()
        assert "socket_timeout" not in base
        assert "retry_on_timeout" not in base
        assert "retry_attempts" not in base

        tuned = RedisConnectionSettings(
            redis_url="redis://x", socket_timeout=1.5, retry_on_timeout=True, retry_attempts=3
        ).client_kwargs()
        assert tuned["socket_timeout"] == 1.5
        assert tuned["retry_on_timeout"] is True
        assert tuned["retry_attempts"] == 3
        json.dumps(tuned)

    def test_socket_connect_timeout_is_opt_in(self):
        # Unset -> absent from the pool key (bare from_url behavior preserved).
        base = RedisConnectionSettings(redis_url="redis://x").client_kwargs()
        assert "socket_connect_timeout" not in base

        tuned = RedisConnectionSettings(redis_url="redis://x", socket_connect_timeout=2.5).client_kwargs()
        assert tuned["socket_connect_timeout"] == 2.5
        json.dumps(tuned)

    def test_socket_connect_timeout_must_be_positive(self):
        with pytest.raises(ValidationError):
            RedisConnectionSettings(redis_url="redis://x", socket_connect_timeout=0)


class TestRedisConnectionOptions:
    def test_connection_options_carry_only_the_knobs_that_are_set(self):
        assert RedisConnectionOptions(retry_attempts=2, retry_on_timeout=True).connection_options() == {
            "retry_attempts": 2,
            "retry_on_timeout": True,
        }
        assert RedisConnectionOptions(socket_timeout=3, socket_connect_timeout=2).connection_options() == {
            "socket_timeout": 3,
            "socket_connect_timeout": 2,
        }

    def test_default_options_are_empty(self):
        assert RedisConnectionOptions().connection_options() == {}

    def test_the_settings_compose_the_options(self):
        assert issubclass(RedisConnectionSettings, RedisConnectionOptions)
        settings = RedisConnectionSettings(redis_url="redis://x", retry_attempts=2, socket_timeout=1.5)
        assert settings.client_kwargs() == {
            "url": "redis://x",
            "max_connections": None,
            "decode_responses": True,
            "env_prefix": "",
            "socket_timeout": 1.5,
            "retry_attempts": 2,
        }


def _pg(**overrides) -> PostgresConnectionSettings:
    """A Postgres settings object with a concrete connection identity (a localhost
    host and an empty password) so ``pg_dsn`` builds; individual tests override the
    fields they exercise."""
    return PostgresConnectionSettings(**{"pg_host": "localhost", "pg_password": SecretStr(""), **overrides})


class TestPostgresConnectionSettings:
    def test_identity_defaults_to_none(self):
        # No hidden localhost/passwordless default: host and password are unset
        # until env supplies them under the database's prefix.
        settings = PostgresConnectionSettings()
        assert settings.pg_host is None
        assert settings.pg_password is None
        # Load-bearing constants are kept, not nulled.
        assert settings.pg_port == 5432
        assert settings.pg_user == "postgres"
        assert settings.pg_db == "postgres"

    def test_pg_dsn_raises_named_error_without_host(self):
        # A None host at DSN construction names the env var that sets it, rather
        # than a bare TypeError.
        with pytest.raises(NotConfiguredError, match=r"Postgres connection is not configured: set PG_HOST\."):
            _ = PostgresConnectionSettings(pg_password=SecretStr("")).pg_dsn

    def test_pg_dsn_raises_named_error_without_password(self):
        # A None password names PG_PASSWORD rather than an AttributeError on
        # None.get_secret_value().
        with pytest.raises(NotConfiguredError, match=r"set PG_PASSWORD\."):
            _ = PostgresConnectionSettings(pg_host="db").pg_dsn

    def test_client_kwargs_raises_named_error_on_none_identity(self):
        # client_kwargs builds the DSN, so the same guard fires through it.
        with pytest.raises(NotConfiguredError, match="Postgres connection is not configured"):
            PostgresConnectionSettings().client_kwargs()

    def test_pg_dsn_named_error_uses_the_class_env_prefix(self):
        # A subclass with its own namespace names ITS prefixed env var.
        class StorePgSettings(PostgresConnectionSettings):
            model_config = SettingsConfigDict(env_prefix="PGSTORE_")

        with pytest.raises(NotConfiguredError, match=r"set PGSTORE_PG_HOST\."):
            _ = StorePgSettings().pg_dsn

    def test_dsn_is_built_from_fields(self):
        settings = PostgresConnectionSettings(
            pg_host="db", pg_port=5433, pg_db="app", pg_user="u", pg_password=SecretStr("p")
        )
        assert settings.pg_dsn == (
            "postgresql://u:p@db:5433/app?connect_timeout=10&options=-c%20statement_timeout%3D60000"
        )

    def test_pg_password_is_masked_outside_the_dsn(self):
        # SecretStr keeps the password out of repr/logs/serialization; the
        # plaintext appears only in the driver DSN. This guards against a silent
        # downgrade back to a plain ``str`` field.
        settings = _pg(pg_user="u", pg_password=SecretStr("s3cr3t"))
        assert "s3cr3t" not in repr(settings)
        assert "s3cr3t" not in settings.model_dump_json()
        assert "s3cr3t" in settings.pg_dsn

    def test_dsn_encodes_reserved_password_chars_and_round_trips(self):
        # Reserved characters in the password (@ / : # ?) are percent-encoded,
        # so the DSN's netloc still targets the configured host and a standard
        # urlsplit + unquote recovers the original credentials exactly.
        settings = PostgresConnectionSettings(
            pg_host="db", pg_port=5433, pg_db="app", pg_user="u", pg_password=SecretStr("p@ss:w/rd#?")
        )
        parts = urlsplit(settings.pg_dsn)
        assert parts.hostname == "db"
        assert parts.port == 5433
        assert parts.path == "/app"
        assert parts.username is not None
        assert unquote(parts.username) == "u"
        assert parts.password is not None
        assert unquote(parts.password) == "p@ss:w/rd#?"

    def test_dsn_brackets_ipv6_host(self):
        # An IPv6 host literal is bracketed so its colons are not parsed as the
        # port separator; urlsplit then recovers the address and the port.
        settings = _pg(pg_host="::1", pg_port=5432, pg_db="app", pg_user="u")
        assert "@[::1]:5432/" in settings.pg_dsn
        parts = urlsplit(settings.pg_dsn)
        assert parts.hostname == "::1"
        assert parts.port == 5432

    def test_dsn_encodes_reserved_db_chars(self):
        # A db name with reserved characters is percent-encoded so it stays a
        # single path segment rather than opening a new path/query.
        settings = _pg(pg_host="db", pg_db="my/db?x", pg_user="u")
        parts = urlsplit(settings.pg_dsn)
        # The db's reserved chars are percent-encoded, so it stays a single path
        # segment; the only query component is the appended libpq timeout params.
        assert unquote(parts.path.lstrip("/")) == "my/db?x"
        assert parts.query.startswith("connect_timeout=")

    def test_client_kwargs_carry_dsn_and_bounds(self):
        # Explicit localhost + empty password: the DSN's netloc form is preserved.
        kwargs = _pg(pg_min_connections=1, pg_max_connections=4).client_kwargs()
        assert kwargs == {
            "dsn": "postgresql://postgres:@localhost:5432/postgres?connect_timeout=10&options=-c%20statement_timeout%3D60000",
            "min_size": 1,
            "max_size": 4,
            "retry_attempts": 0,
            # A passenger for the pool name, not identity; the unprefixed base carries none.
            "env_prefix": "",
        }
        json.dumps(kwargs)

    def test_dsn_carries_default_connect_and_statement_timeouts(self):
        # Default 10s connect + 60s statement -> connect_timeout=10 and a
        # percent-encoded ``-c statement_timeout=60000`` (whole ms).
        dsn = _pg(pg_user="u").pg_dsn
        assert "connect_timeout=10" in dsn
        assert "options=-c%20statement_timeout%3D60000" in dsn
        # The options value survives a standard query parse back to the raw form.
        query = parse_qs(urlsplit(dsn).query)
        assert query["connect_timeout"] == ["10"]
        assert query["options"] == ["-c statement_timeout=60000"]

    def test_dsn_statement_timeout_converts_seconds_to_integer_ms(self):
        # 1.5s -> 1500ms, emitted as an integer (no fractional milliseconds).
        dsn = _pg(pg_user="u", pg_statement_timeout_seconds=1.5).pg_dsn
        assert "options=-c%20statement_timeout%3D1500" in dsn
        assert parse_qs(urlsplit(dsn).query)["options"] == ["-c statement_timeout=1500"]

    def test_dsn_sub_millisecond_statement_timeout_never_disables_the_bound(self):
        # A positive sub-millisecond value (gt=0 admits it) must round UP to 1 ms, not
        # floor to ``statement_timeout=0`` — which Postgres reads as DISABLED
        # (unbounded), the opposite of a configured bound.
        dsn = _pg(pg_user="u", pg_statement_timeout_seconds=0.0009).pg_dsn
        assert parse_qs(urlsplit(dsn).query)["options"] == ["-c statement_timeout=1"]

    def test_dsn_respects_custom_connect_timeout(self):
        dsn = _pg(pg_user="u", pg_connect_timeout=3).pg_dsn
        assert parse_qs(urlsplit(dsn).query)["connect_timeout"] == ["3"]

    def test_pg_retry_attempts_defaults_to_zero(self):
        assert PostgresConnectionSettings().pg_retry_attempts == 0
        assert PostgresConnectionOptions().pg_retry_attempts == 0
        assert issubclass(PostgresConnectionSettings, PostgresConnectionOptions)

    def test_pg_retry_attempts_is_read_under_the_database_prefix(self, monkeypatch):
        from tai42_kit.db import database_settings

        monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_HOST", "h")
        monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "s3cr3t")
        monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_RETRY_ATTEMPTS", "3")
        settings = database_settings("default")
        assert settings.pg_retry_attempts == 3
        assert settings.client_kwargs()["retry_attempts"] == 3

    def test_negative_pg_retry_attempts_is_rejected(self):
        with pytest.raises(ValidationError):
            PostgresConnectionSettings(pg_retry_attempts=-1)

    def test_client_kwargs_carry_the_retry_attempts(self):
        assert _pg(pg_retry_attempts=4).client_kwargs()["retry_attempts"] == 4

    def test_non_positive_timeouts_are_rejected(self):
        with pytest.raises(ValidationError):
            PostgresConnectionSettings(pg_connect_timeout=0)
        with pytest.raises(ValidationError):
            PostgresConnectionSettings(pg_statement_timeout_seconds=0)


@pytest.mark.parametrize(
    ("low", "high", "rule"),
    [
        (20, 10, r"PG_MIN_CONNECTIONS \(20\) must not exceed PG_MAX_CONNECTIONS \(10\)"),
        (-1, 10, "greater than or equal to 0"),
        (0, 0, "greater than or equal to 1"),
    ],
)
def test_a_pool_size_the_pool_refuses_is_refused_by_the_settings(low: int, high: int, rule: str) -> None:
    with pytest.raises(ValidationError, match=rule):
        _pg(pg_min_connections=low, pg_max_connections=high)


@pytest.mark.parametrize(("low", "high"), [(0, 1), (3, 3)])
def test_a_pool_size_at_its_bounds_is_read(low: int, high: int) -> None:
    kwargs = _pg(pg_min_connections=low, pg_max_connections=high).client_kwargs()

    assert (kwargs["min_size"], kwargs["max_size"]) == (low, high)


def test_blocking_read_settings_lift_the_socket_timeout_alone():
    settings = RedisConnectionSettings(redis_url="redis://x", socket_timeout=2, socket_connect_timeout=1)
    blocking = blocking_read_settings(settings)
    assert blocking.client_kwargs() == {k: v for k, v in settings.client_kwargs().items() if k != "socket_timeout"}
    assert settings.socket_timeout == 2
