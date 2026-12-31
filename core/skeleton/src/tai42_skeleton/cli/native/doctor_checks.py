"""The read-only environment health checks ``tai doctor`` runs and renders."""

from __future__ import annotations

import os
import platform
from collections.abc import Awaitable, Collection
from dataclasses import dataclass
from typing import cast

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsError
from tai42_kit.clients import PostgresConnectionSettings, client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import (
    AdminIdentityIncompleteError,
    DatabaseNotConfiguredError,
    MigrationError,
    component_binding,
    component_migrator_settings,
    database_password_env,
    migration_status,
    named_database_settings,
    out_of_date_text,
)
from tai42_kit.logging import redact_url_userinfo
from tai42_kit.model_refusals import refused_fields_text
from tai42_kit.settings import NotConfiguredError, present_env_value, settings_value_refusals

from tai42_skeleton.app.applied_env import apply_stored_env
from tai42_skeleton.config import ConfigManagerFactory
from tai42_skeleton.config.config_mode import config_mode
from tai42_skeleton.db import SKELETON_COMPONENT, discover_all_migration_chains
from tai42_skeleton.db.boot_gate import REMEDIATION
from tai42_skeleton.db.discovery import chain_skip_message, unlocatable_message

OK = "ok"
FAIL = "fail"
INFO = "info"


@dataclass(frozen=True)
class Check:
    """One diagnostic check result: its ``name``, ``status``, and human-readable ``detail``."""

    name: str
    status: str
    detail: str


def _pg_target(settings: PostgresConnectionSettings) -> str:
    """A credential-free description of the Postgres target."""
    return f"{settings.pg_host}:{settings.pg_port}/{settings.pg_db}"


def _redact_url(url: str | None) -> str:
    """Mask the userinfo and the query of a connection URL, keeping the rest but its fragment for diagnosis."""
    if not url:
        return "(unset)"
    address, query, _ = redact_url_userinfo(url).partition("#")[0].partition("?")
    return f"{address}?***" if query else address


# The settings that give the connector store's Redis address, the first one set winning.
_REDIS_URL_SETTINGS = ("CONNECTOR_STORE_REDIS_URL", "TAI_DEFAULT_REDIS_URL")


def _redis_url_setting(url: str) -> str:
    """The setting ``url`` came from; both names where the process env holds it under neither."""
    set_by = (name for name in _REDIS_URL_SETTINGS if present_env_value(os.environ, name) == url)
    return next(set_by, " or ".join(_REDIS_URL_SETTINGS))


def _splits_its_password(url: str) -> bool:
    """Whether an ``@`` stands after the authority, so the authority may be the start of an unescaped password."""
    address = url.partition("://")[2]
    end = next((index for index, char in enumerate(address) if char in "/?#"), len(address))
    return "@" in address[end:]


def _setting_refusals(groups: Collection[type[BaseSettings]], exc: ValueError) -> str:
    """What the settings ``groups`` refuse of the env, each by its setting's name and rule, never its value.

    ``exc`` is the refusal met reading them; it is raised when the env accounts for none.
    """
    refusals = sorted({item.text for item in settings_value_refusals(groups) if item.group in groups})
    if not refusals:
        raise exc
    return "; ".join(refusals)


def _probe_config_mode() -> Check:
    """Name the config mode and apply the settings its store holds, which every later check reads.

    A config provider raises errors of its own classes, so whatever it raises is this check's failure.
    """
    mode = config_mode()
    try:
        apply_stored_env(ConfigManagerFactory.create())
    except ValidationError as exc:
        # The error's own text quotes the values it refuses.
        return Check("config-mode", FAIL, f"{mode}: cannot read the stored settings: {refused_fields_text(exc)}")
    except Exception as exc:
        return Check("config-mode", FAIL, f"{mode}: cannot read the stored settings: {exc}")
    return Check("config-mode", INFO, mode)


def _feature_checks() -> list[Check]:
    """One check per gated feature: ``ok`` when on, ``info`` when off, a legal state.

    A setting the server could not read either fails the check of the feature that needs it.
    """
    from tai42_skeleton.app.kind_status import gated_feature_row, gated_features, summary_line

    checks: list[Check] = []
    for kind, feature in gated_features().items():
        try:
            row = gated_feature_row(feature)
        except ValidationError as exc:
            # The error's own text quotes the values it refuses.
            checks.append(Check(kind, FAIL, refused_fields_text(exc)))
        except SettingsError as exc:
            checks.append(Check(kind, FAIL, str(exc)))
        else:
            checks.append(Check(kind, OK if row.state == "active" else INFO, summary_line(row)))
    return checks


async def _probe_postgres(settings: PostgresConnectionSettings) -> Check:
    import psycopg

    try:
        async with (
            client_ctx(PostgresClient, settings, fresh=True) as pool,
            pool.connection() as conn,
        ):
            await conn.execute("SELECT 1")
    except psycopg.OperationalError as exc:
        return Check("postgres", FAIL, f"cannot connect to {_pg_target(settings)}: {exc}")
    except (NotConfiguredError, ValueError) as exc:
        # The kit's named unset or malformed connection error — a clean check line, never a
        # traceback.
        return Check("postgres", FAIL, str(exc))
    return Check("postgres", OK, f"connected to {_pg_target(settings)}")


async def _probe_schema() -> Check:
    """Report per-component migration-chain status via the runner.

    ``migration_status`` never raises on a mismatch — a pending migration, a changed file or a
    database ahead of the code comes back as data, rendered here as a FAIL naming each cause
    with the boot gate's advice. A chain whose component is off is a valid state: the detail
    names it and why it is off, and it does not fail the check. An installed distribution whose
    packages no installed metadata records (an editable install served by an import hook) and
    the manifest does not load is named in the detail the same way. A connection failure (whose
    error names the database), a malformed setting of a named database, an unset one the
    connection needs, a malformed installed-plugin chain or an unreadable installed metadata
    file (a kit :class:`~tai42_kit.db.MigrationError` from discovery/checksum), or a component
    bound to an unconfigured named database (a kit
    :class:`~tai42_kit.db.DatabaseNotConfiguredError`, which names the env var) or one with a
    half-set admin identity (a kit :class:`~tai42_kit.db.AdminIdentityIncompleteError`, which
    names both admin vars) is caught and rendered as a FAIL so the diagnostic stays a
    diagnostic; every other error propagates so a broken probe is never mistaken for a clean
    schema. Discovery covers the chain of every installed plugin, whether or not the manifest
    loads it, and of every plugin the persisted manifest loads.
    """
    import psycopg

    try:
        discovery = discover_all_migration_chains()
        statuses = await migration_status(discovery.entries)
    except (psycopg.OperationalError, MigrationError) as exc:
        return Check("schema", FAIL, f"cannot inspect schema: {exc}")
    except ValidationError as exc:
        return Check("schema", FAIL, _setting_refusals(named_database_settings(os.environ), exc))
    except (DatabaseNotConfiguredError, AdminIdentityIncompleteError, NotConfiguredError) as exc:
        return Check("schema", FAIL, str(exc))
    off = "".join(
        [
            *(f"; {chain_skip_message(skip)}" for skip in discovery.skipped),
            *(f"; {unlocatable_message(item)}" for item in discovery.unlocatable),
        ]
    )
    stale = [status for status in statuses if not status.is_up_to_date]
    if stale:
        return Check("schema", FAIL, f"out of date: {out_of_date_text(stale)}. {REMEDIATION}{off}")
    return Check("schema", OK, f"all {len(statuses)} component(s) up to date{off}")


async def _probe_redis() -> Check:
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from tai42_skeleton.connectors.settings import (
        ConnectorStoreRedisSettings,
        ConnectorStoreSettings,
        connector_store_settings,
    )

    try:
        redis_settings = connector_store_settings().redis
    except (ValidationError, SettingsError) as exc:
        return Check("redis", FAIL, _setting_refusals((ConnectorStoreSettings, ConnectorStoreRedisSettings), exc))
    url = redis_settings.redis_url
    hidden = url is not None and _splits_its_password(url)
    target = f"the address {_redis_url_setting(url)} gives" if url and hidden else _redact_url(url)
    try:
        async with client_ctx(RedisClient, redis_settings, fresh=True) as client:
            # redis-py types ``ping`` against its sync client (-> bool); the async
            # client returns the awaitable it is called on here.
            await cast("Awaitable[bool]", client.ping())
    except (RedisConnectionError, RedisTimeoutError, OSError) as exc:
        # The driver names the host and port it read, which a split password's start may be.
        return Check("redis", FAIL, f"cannot connect to {target}" + ("" if hidden else f": {exc}"))
    except NotConfiguredError as exc:
        return Check("redis", FAIL, str(exc))
    except ValueError:
        # The parser's text quotes what it could not read, which may be a part of the password.
        setting = " or ".join(_REDIS_URL_SETTINGS) if url is None else _redis_url_setting(url)
        return Check(
            "redis",
            FAIL,
            f"{setting} is not a readable Redis address: it starts with redis://, rediss:// or unix://, and a "
            "'#', '/', '?' or '@' of its password is percent-encoded",
        )
    return Check("redis", OK, f"connected to {target}")


async def _probe_plugins() -> list[Check]:
    """One check per plugin environment and per server directory the store does not name, read under the shared lock.

    The checks share :func:`~tai42_skeleton.marketplace.environments.verify.verify_environments`
    with ``tai marketplace rebuild``; a failing one reads as the refusal a server start would
    print, without the refusal. A server directory the store does not name fails when it holds
    a ``current`` build and is an ``info`` line saying it is left over when it holds none. An
    unset ``TAI_PLUGINS_DIR`` with packaged plugins recorded is one failing ``plugins`` check.
    """
    import psycopg

    from tai42_skeleton.marketplace.environments.settings import configured_plugins_dir
    from tai42_skeleton.marketplace.environments.verify import LEFT_OVER, verify_environments
    from tai42_skeleton.marketplace.errors import MarketplaceError
    from tai42_skeleton.marketplace.locks import fleet_lock_shared
    from tai42_skeleton.marketplace.store import MarketplaceInstallStore

    try:
        async with fleet_lock_shared():
            rows = await MarketplaceInstallStore().list_installed()
            verification = verify_environments(configured_plugins_dir(), rows)
    except (OSError, MarketplaceError, psycopg.OperationalError) as exc:
        return [Check("plugins", FAIL, f"cannot read the plugin environments: {exc}")]
    if verification.unset is not None:
        return [Check("plugins", FAIL, verification.unset.report_text())]
    checks = [
        Check(
            f"plugins: {status.label}",
            OK if status.finding is None else FAIL,
            status.summary() if status.finding is None else status.finding.report_text(),
        )
        for status in verification.environments
    ]
    return checks + [
        Check(
            f"plugins: {orphan.label}",
            INFO if orphan.finding is None else FAIL,
            LEFT_OVER if orphan.finding is None else orphan.finding.report_text(),
        )
        for orphan in verification.orphans
    ]


async def run_checks() -> list[Check]:
    """Run every check in order, skipping the probes a failed earlier check makes meaningless."""
    checks = [Check("python", INFO, platform.python_version()), _probe_config_mode()]
    # Without the stored settings, no later check would read the services the server uses.
    if checks[-1].status == FAIL:
        return checks
    checks += _feature_checks()
    try:
        settings = component_migrator_settings(SKELETON_COMPONENT)
    except DatabaseNotConfiguredError as exc:
        # A plugin with a database of its own is checked all the same.
        return [*checks, Check("postgres", FAIL, str(exc)), await _probe_schema(), await _probe_redis()]
    except (AdminIdentityIncompleteError, ValidationError) as exc:
        detail = str(exc)
        if isinstance(exc, ValidationError):
            password_env = database_password_env(component_binding(SKELETON_COMPONENT))
            detail = _setting_refusals(named_database_settings([password_env]), exc)
        checks.append(Check("postgres", FAIL, detail))
        checks.append(await _probe_redis())
        return checks
    postgres = await _probe_postgres(settings)
    checks.append(postgres)
    # The schema probe needs a live connection; skip it (rather than double-report
    # the connection failure) when Postgres itself is unreachable.
    if postgres.status == OK:
        schema = await _probe_schema()
        checks.append(schema)
        # The plugin checks read the install store, a table of the skeleton schema.
        if schema.status == OK:
            checks += await _probe_plugins()
    checks.append(await _probe_redis())
    return checks
