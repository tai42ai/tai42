"""Harness servers and the stack-profile fixtures, plus the opt-in collection gates.

Session infra, the ``fresh_stack`` factory, variant-run identification, and the
failure-diagnostics hook live in the published ``tai42_e2e.pytest_plugin`` (loaded
via its pytest11 entry point); this conftest wires only the profiles and net stubs
specific to this repo's suites. Stacks are module-scoped (built lazily, torn down
at module end) so the ~5-6 profiles cap the boot count within the speed budget.
Every stack is isolated by a per-stack Postgres database (a template clone) and a
Redis logical DB, so tests in one module never see another's state."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import pytest
from psycopg import sql

from tai42_e2e import Infra, StackResources, ports
from tai42_e2e.booting import boot_seeded_stack, boot_stack, connector_keys
from tai42_e2e.channel_stubs import SLACK_TEAM, FakeSlack, FakeTelegram, FakeTwilio, FakeWhatsApp
from tai42_e2e.connections import (
    connect_channel_accounts,
    connect_shared,
    name_default_connections,
)
from tai42_e2e.keys import signed_in_member
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import (
    BRIDGE_TWILIO_FROM,
    BRIDGE_TWILIO_FROM_B,
    BRIDGE_WHATSAPP_PHONE_ID,
    BRIDGE_WHATSAPP_PHONE_ID_B,
    BRIDGE_WHATSAPP_PHONE_ID_C,
    OWNERSHIP_MEMBERS,
    POSTGRES_MCP_PROBE_ROW_NAME,
    POSTGRES_MCP_PROBE_SCHEMA,
    POSTGRES_MCP_PROBE_TABLE,
    STRIPE_CONNECTOR,
    TELEGRAM_BOT_ID,
    build_access_controlled_doors_stack,
    build_accounts_fresh_stack,
    build_accounts_stack,
    build_agents_stack,
    build_api_router_stack,
    build_async_park_authz_stack,
    build_async_park_stack,
    build_auth_stack,
    build_bare_stack,
    build_bridge_publishing_stack,
    build_bridge_stack,
    build_caller_cap_stack,
    build_caller_stack,
    build_caller_sweep_stack,
    build_channel_accounts_stack,
    build_channel_stack,
    build_claude_agent_stack,
    build_claude_docker_stack,
    build_claude_gateway_stack,
    build_connections_stack,
    build_core_stack,
    build_dead_collector_monitoring_stack,
    build_default_router_stack,
    build_discovered_connectors_stack,
    build_doors_stack,
    build_embed_prefix_stack,
    build_embed_stack,
    build_extensions_stack,
    build_media_bridge_no_store_stack,
    build_media_bridge_stack,
    build_memory_stack,
    build_minimal_stack,
    build_monitoring_stack,
    build_off_stack,
    build_owned_keys_stack,
    build_ownership_no_accounts_stack,
    build_ownership_stack,
    build_postgres_mcp_stack,
    build_projection_authz_stack,
    build_projection_stack,
    build_recycle_stack,
    build_replicas_stack,
    build_route_park_stack,
    build_runs_scope_stack,
    build_sandbox_local_claude_stack,
    build_sandbox_local_stack,
    build_sandbox_stack,
    build_schedule_stack,
    build_seams_stack,
    build_session_routes_stack,
    build_sessions_clock_stack,
    build_sessions_retention_stack,
    build_sessions_stack,
    build_sessions_takeover_stack,
    build_sessions_without_public_address_stack,
    build_setup_stack,
    build_shipped_connectors_stack,
    build_sse_auth_stack,
    build_stripe_stack,
    build_web_media_expiry_stack,
    build_web_media_no_store_stack,
    build_web_media_stack,
    build_whatsapp_bare_stack,
    build_working_signal_capped_stack,
    build_working_signal_stack,
    stripe_connection_fields,
)
from tai42_e2e.manifests.monitoring import compose_monitoring_resources
from tai42_e2e.manifests.sessions import SESSIONS_CLOCK_IDLE_SECONDS
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.oauth_mcp_server import OAuthMcpServer
from tai42_e2e.principals import ensure_members_principals
from tai42_e2e.pytest_plugin import gated_collect_ignore
from tai42_e2e.recording_proxy import RecordingConnectProxy, TargetServer
from tai42_e2e.refusing_proxy import RefusingProxy
from tai42_e2e.sandbox_profiles import set_default_idle_seconds
from tai42_e2e.seeding import (
    seed_admin_bypass_authz,
    seed_bootstrap_key,
    seed_bridge_authz,
    seed_projection_authz,
    seed_stripe_authz,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_service_postgres
from tai42_e2e.started_servers import started
from tai42_e2e.stripe_stub import FakeStripe
from tai42_e2e.topology import StackConfig
from tai42_e2e.variants import Variants

# The monitoring / marketplace / fleet / docker-sandbox / memory suites only collect
# when their opt-in gate is on. ``infra`` and ``fresh_stack`` come from the pytest11 plugin.
_gate = HarnessSettings()
collect_ignore_glob: list[str] = gated_collect_ignore(
    {
        "monitoring": _gate.monitoring,
        "marketplace": _gate.marketplace,
        "fleet": _gate.fleet,
        "sandbox_docker": _gate.sandbox_docker,
        "memory": _gate.memory,
    }
)


# ---- harness servers ----------------------------------------------------


@pytest.fixture(scope="session")
def llm_stub() -> Iterator[LlmStub]:
    yield from started(LlmStub())


@pytest.fixture(scope="session")
def target_server() -> Iterator[TargetServer]:
    yield from started(TargetServer())


@pytest.fixture(scope="session")
def connect_proxy() -> Iterator[RecordingConnectProxy]:
    yield from started(RecordingConnectProxy())


@pytest.fixture(scope="session")
def refusing_proxy() -> Iterator[RefusingProxy]:
    yield from started(RefusingProxy())


@pytest.fixture(scope="session")
def oauth_idp() -> Iterator[OAuthIdp]:
    yield from started(OAuthIdp())


@pytest.fixture(scope="session")
def fake_telegram() -> Iterator[FakeTelegram]:
    """In-process recording stub of the Telegram Bot API (the channel profile's
    ``CHANNEL_TELEGRAM_API_BASE_URL`` target). Session-scoped like the other net
    fixtures; the channel test modules reset it per test and filter by ``uniq``."""
    yield from started(FakeTelegram())


@pytest.fixture(scope="session")
def fake_slack() -> Iterator[FakeSlack]:
    """In-process recording stub of the Slack Web + Events API."""
    yield from started(FakeSlack())


@pytest.fixture(scope="session")
def fake_twilio() -> Iterator[FakeTwilio]:
    """In-process recording stub of the Twilio REST Messages API."""
    yield from started(FakeTwilio())


@pytest.fixture(scope="session")
def fake_whatsapp() -> Iterator[FakeWhatsApp]:
    """In-process recording stub of the Meta WhatsApp (Graph) API."""
    yield from started(FakeWhatsApp())


@pytest.fixture(scope="session")
def fake_stripe() -> Iterator[FakeStripe]:
    """In-process recording stub of Stripe's Checkout Session REST API (the payments
    stack's ``STRIPE_API_BASE`` target). Session-scoped like the other net fixtures; the
    payment test module resets it between its two tests."""
    yield from started(FakeStripe())


# ---- resource allocation + stack boot ----------------------------------

# The allocate-build-boot orchestration lives in the harness library so a per-suite
# conftest can reuse it without a cross-conftest import. Aliased to the private name the
# fixtures below call.
_boot = boot_stack


@pytest.fixture(scope="module")
def core_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from _boot(infra, tmp_path_factory.mktemp("core"), build_core_stack)


@pytest.fixture(scope="module")
def default_router_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """A stack booted on the DEFAULT router set (``default_routers="all"`` with no
    ``routers_modules``) — the route-coverage guard asserts every Studio feature
    route the skeleton default-mounts answers non-404 on this bare manifest."""
    yield from _boot(infra, tmp_path_factory.mktemp("default-router"), build_default_router_stack)


@pytest.fixture(scope="module")
def api_router_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """A stack booted HEADLESS (``default_routers="api"`` with no ``routers_modules``)
    — the loader mounts the default API routers but NOT the SPA catch-all. The router-modes
    boot test asserts ``/api/*`` answers while ``/`` has no SPA shell."""
    yield from _boot(infra, tmp_path_factory.mktemp("api-router"), build_api_router_stack)


@pytest.fixture(scope="module")
def minimal_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The smallest bootable stack (``default_routers="none"`` with an explicit
    four-router list) — the router-modes boot test uses it as the opt-out archetype: a listed
    router mounts, a defaulted-but-unlisted router (e.g. ``/api/backup``) stays 404."""
    yield from _boot(infra, tmp_path_factory.mktemp("minimal"), build_minimal_stack)


@pytest.fixture(scope="module")
def bare_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """A stack that MOUNTS the storage + backend doors but registers no storage
    provider and no backend — the absent-provider profile the ``present: false`` /
    501 door assertions drive."""
    yield from _boot(infra, tmp_path_factory.mktemp("bare"), build_bare_stack)


@pytest.fixture(scope="module")
def off_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The all-features-OFF profile: the whole default router surface mounted
    but no feature Redis and no default PG, so every DB-backed feature is
    unconfigured. The doctrine spec in ``tests/off`` pins the whole OFF matrix
    against it. No backend, so the module is ``backendless`` (default leg only)."""
    yield from _boot(infra, tmp_path_factory.mktemp("off"), build_off_stack)


@pytest.fixture(scope="module")
def embed_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The embed deployment shape: a user-owned uvicorn process serving a host
    FastAPI app that mounts ``create_app()``, plus one backend-worker sibling."""
    yield from _boot(infra, tmp_path_factory.mktemp("embed"), build_embed_stack)


@pytest.fixture(scope="module")
def embed_prefix_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The embed host serving the tai app under ``/mnt`` with access control ON and the seeded
    root key: every request reaches the app with ``root_path="/mnt"``."""
    yield from _boot(infra, tmp_path_factory.mktemp("embed-prefix"), build_embed_prefix_stack, seed_auth=True)


@pytest.fixture(scope="module")
def sse_auth_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """``tai serve --transport sse`` with access control ON and the seeded root key."""
    yield from _boot(infra, tmp_path_factory.mktemp("sse-auth"), build_sse_auth_stack, seed_auth=True)


@pytest.fixture(scope="module")
def replicas_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    resource_kwargs = {
        "gh_webhook_secret": secrets.token_hex(16),
        "stripe_webhook_secret": secrets.token_hex(16),
    }
    yield from _boot(infra, tmp_path_factory.mktemp("replicas"), build_replicas_stack, resource_kwargs=resource_kwargs)


@pytest.fixture(scope="module")
def recycle_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from _boot(infra, tmp_path_factory.mktemp("recycle"), build_recycle_stack)


@pytest.fixture(scope="module")
def async_park_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """REPLICAS, no backend — the async ``ask`` park lifecycle stack (park on A,
    resolve on B via an answer or the 1s expiry reaper)."""
    yield from _boot(infra, tmp_path_factory.mktemp("async-park"), build_async_park_stack)


@pytest.fixture(scope="module")
def async_park_authz_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The async-park stack with access control ON, its stack token the seeded root key — the
    park rebind under a restricted key, answered by another identity."""
    yield from _boot(infra, tmp_path_factory.mktemp("async-park-authz"), build_async_park_authz_stack, seed_auth=True)


@pytest.fixture(scope="module")
def caller_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """REPLICAS, no backend — the caller-ask park/kill/waiting-outcome stack (the tool-runs
    subject door + hooks + interactions, expiry reaper pinned to 1s)."""
    yield from _boot(infra, tmp_path_factory.mktemp("caller"), build_caller_stack)


@pytest.fixture(scope="module")
def caller_cap_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The caller-ask stack with ``INTERACTIONS_MAX_CONCURRENT_CALLER=1`` — the separate-cap leg."""
    yield from _boot(infra, tmp_path_factory.mktemp("caller-cap"), build_caller_cap_stack)


@pytest.fixture(scope="module")
def caller_sweep_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The caller-ask stack with a short retention horizon (``INTERACTIONS_IDLE_TTL_SECONDS=5``) —
    the untaken-outcome retention-sweep leg."""
    yield from _boot(infra, tmp_path_factory.mktemp("caller-sweep"), build_caller_sweep_stack)


@pytest.fixture(scope="module")
def auth_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from _boot(infra, tmp_path_factory.mktemp("auth"), build_auth_stack, seed_auth=True)


@pytest.fixture(scope="module")
def setup_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """Access control ON with the redis provider and NO seeded key (``seed_auth=False``)
    — the fresh install where the public ``/api/setup`` door initializes the deployment
    behind the pinned setup token."""
    yield from _boot(infra, tmp_path_factory.mktemp("setup"), build_setup_stack, seed_auth=False)


@pytest.fixture
def fresh_setup_stack(fresh_stack) -> TaiStack:
    """A function-scoped, un-initialized setup stack for the setup-door lifecycle specs.

    The setup door is ONE-SHOT (409 once a principal other than the deployment's own exists) and
    its per-IP throttle keys on the shared loopback peer, so a scenario that initializes or floods
    the gate needs a pristine deployment of its OWN — a module-scoped stack would leak that state to the next
    spec (and the split matrix gives no ordering guarantee). Each call builds a fresh
    ``build_setup_stack`` torn down at test end."""
    return fresh_stack(build_setup_stack)


@pytest.fixture(scope="module")
def owned_keys_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The auth stack plus the Postgres accounts provider — the owned-key suite's own
    deployment. Seeded with the ``e2e-owner`` admin principal and its ``e2e-root`` key
    (``seed_auth=True``); the accounts provider adds the human-session mint path the
    suite provisions owners through, alongside the identity provider that answers keys."""
    yield from _boot(infra, tmp_path_factory.mktemp("owned-keys"), build_owned_keys_stack, seed_auth=True)


@pytest.fixture(scope="module")
def sessions_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp) -> Iterator[TaiStack]:
    """The template family's stack with the sessions and media doors over the fake sandbox provider and the
    fake kinds: the home of every set that drives a session. The kind's connections are signed in through the
    stub sign-in service, over random connector keys. Seeded with a root key (``seed_auth=True``)."""
    resource_kwargs = {
        "idp_base_url": oauth_idp.base_url,
        **connector_keys(),
    }
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("sessions"),
        build_sessions_stack,
        resource_kwargs=resource_kwargs,
        seed_auth=True,
    )


def _boot_sleepy(
    boot: Callable[..., Iterator[TaiStack]],
    infra: Infra,
    root: Path,
    builder: Callable[[StackResources, Variants], StackConfig],
    **options: Any,
) -> Iterator[TaiStack]:
    """The stack ``boot`` gives, its sessions under the default sandbox profile asleep after
    ``SESSIONS_CLOCK_IDLE_SECONDS`` idle."""
    with contextlib.contextmanager(boot)(infra, root, builder, **options) as stack:
        asyncio.run(set_default_idle_seconds(stack.api(), SESSIONS_CLOCK_IDLE_SECONDS))
        yield stack


def _boot_ownership(
    infra: Infra,
    root: Path,
    builder: Callable[[StackResources, Variants], StackConfig],
    resource_kwargs: dict[str, str] | None = None,
) -> Iterator[TaiStack]:
    """Boot an ownership stack seeded with a root key, holding every principal its neutral provider lists:
    ``OWNERSHIP_MEMBERS``'s principals, editors, created through the principals door before any case runs."""
    with boot_seeded_stack(
        infra, root, builder, functools.partial(seed_bootstrap_key, infra), resource_kwargs=resource_kwargs
    ) as (stack, _):
        asyncio.run(ensure_members_principals(stack.api(), OWNERSHIP_MEMBERS))
        yield stack


@pytest.fixture(scope="module")
def ownership_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp) -> Iterator[TaiStack]:
    """The session-routes stack with the ownership door and the fixture's owned kinds:
    the home of the administrator's acts and of an ended principal's. Its connections are signed in through the stub
    sign-in service."""
    resource_kwargs = {
        "idp_base_url": oauth_idp.base_url,
        **connector_keys(),
    }
    yield from _boot_ownership(
        infra, tmp_path_factory.mktemp("ownership"), build_ownership_stack, resource_kwargs=resource_kwargs
    )


@pytest.fixture(scope="module")
def ownership_idle_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The ownership stack whose idle sessions sleep within seconds: a session's wake comes after an administrator's
    act on its sources."""
    yield from _boot_sleepy(_boot_ownership, infra, tmp_path_factory.mktemp("ownership-idle"), build_ownership_stack)


@pytest.fixture(scope="module")
def ownership_no_accounts_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    """The ownership stack with no accounts provider, whose one administrator is the seeded root principal: it
    restarts with access control off. Its connections are signed in through the stub sign-in service."""
    resource_kwargs = {
        "idp_base_url": oauth_idp.base_url,
        **connector_keys(),
    }
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("ownership-no-accounts"),
        build_ownership_no_accounts_stack,
        resource_kwargs=resource_kwargs,
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def sessions_takeover_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack whose holders' leases lapse and are taken over by the walk within seconds, with no backend
    process: a serve replica holds each session."""
    yield from _boot(infra, tmp_path_factory.mktemp("sessions-takeover"), build_sessions_takeover_stack, seed_auth=True)


@pytest.fixture(scope="module")
def session_routes_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    """The short-lease sessions stack with the conversation routes, the recording channels and a backend process: a
    route-opened session's home, its holder lost within a case. Its connections are made over random connector keys.
    Seeded with a root key (``seed_auth=True``)."""
    resource_kwargs = {
        "idp_base_url": oauth_idp.base_url,
        **connector_keys(),
    }
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("session-routes"),
        build_session_routes_stack,
        resource_kwargs=resource_kwargs,
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def sessions_clock_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack whose sessions sleep and expire within seconds, its walk every second."""
    yield from _boot_sleepy(
        _boot, infra, tmp_path_factory.mktemp("sessions-clock"), build_sessions_clock_stack, seed_auth=True
    )


@pytest.fixture(scope="module")
def sessions_retention_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The clock stack whose ended sessions are removed within seconds of their end."""
    yield from _boot_sleepy(
        _boot, infra, tmp_path_factory.mktemp("sessions-retention"), build_sessions_retention_stack, seed_auth=True
    )


@pytest.fixture(scope="module")
def sessions_without_public_address_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack with no deployment public address, where the machinery refuses an ``external`` ask."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("sessions-without-public-address"),
        build_sessions_without_public_address_stack,
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def runs_scope_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The owned-keys deployment with the seams probes and a recording monitoring backend — the
    runs index read under each caller's scope. Seeded like ``owned_keys_stack``."""
    yield from _boot(infra, tmp_path_factory.mktemp("runs-scope"), build_runs_scope_stack, seed_auth=True)


@pytest.fixture(scope="module")
def accounts_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """REPLICAS access-control stack with the Postgres accounts provider (password
    login, sessions, invites) alongside the redis key provider — so a spec resolves
    ``tai-sess-`` sessions and ``sk-`` keys against one deployment. Its connector keys
    turn the connectors on. Seeded with a root key like ``auth_stack``."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("accounts"),
        build_accounts_stack,
        resource_kwargs=connector_keys(),
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def accounts_fresh_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """A one-worker, busless accounts stack with NO seeded owner (``seed_auth=False``) — the
    fresh install the setup door initializes, so a spec proves setup + password/invite login
    on a real fresh accounts deployment. ``needs_setup`` is true until the owner is created."""
    yield from _boot(infra, tmp_path_factory.mktemp("accounts-fresh"), build_accounts_fresh_stack, seed_auth=False)


@pytest.fixture(scope="module")
def channel_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_telegram: FakeTelegram,
    fake_slack: FakeSlack,
    fake_twilio: FakeTwilio,
) -> Iterator[TaiStack]:
    """REPLICAS, no backend worker, all four channel plugins loaded (telegram, slack,
    twilio, web) — the channel cross-worker loop / allowlist / notify / config-error
    home. Points each vendor plugin's outbound API base URL at that medium's in-process
    stub; web has no vendor, so its own public routes are the medium. After boot each vendor
    plugin's account is connected and named its default, so a send names no sender."""
    resource_kwargs = {
        "telegram_api_base_url": fake_telegram.api_base_url,
        "slack_api_base_url": fake_slack.api_base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
        **connector_keys(),
    }
    booted = contextlib.contextmanager(_boot)(
        infra, tmp_path_factory.mktemp("channel"), build_channel_stack, resource_kwargs=resource_kwargs
    )
    with booted as stack:
        # A target's accounts are its own.
        if infra.target is None:
            asyncio.run(_connect_the_default_accounts(stack))
        yield stack


async def _connect_the_default_accounts(stack: TaiStack) -> None:
    api = stack.api(port=stack.port_a)
    defaults = await connect_channel_accounts(api, {"telegram": (None,), "slack": (None,), "twilio": (None,)})
    await name_default_connections(api, defaults)


@pytest.fixture(scope="module")
def channel_accounts_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """REPLICAS, no backend worker, access control on with people signing in, over the two fixture
    channels whose accounts are connections and the tool item using one of them — the home of a
    channel's accounts: connected, shared, routed, probed and refused. Seeded with a root key."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("channel-accounts"),
        build_channel_accounts_stack,
        resource_kwargs=connector_keys(),
        seed_auth=True,
    )


#: The accounts connected on every bridge profile, and those the media-bridge profiles add.
_BRIDGE_ACCOUNTS: dict[str, tuple[str, ...]] = {
    "twilio": (BRIDGE_TWILIO_FROM, BRIDGE_TWILIO_FROM_B),
    "whatsapp": (BRIDGE_WHATSAPP_PHONE_ID, BRIDGE_WHATSAPP_PHONE_ID_B, BRIDGE_WHATSAPP_PHONE_ID_C),
}
_MEDIA_BRIDGE_ACCOUNTS: dict[str, tuple[str, ...]] = {
    **_BRIDGE_ACCOUNTS,
    "telegram": (TELEGRAM_BOT_ID,),
    "slack": (SLACK_TEAM,),
}

#: Per bridge profile's stack, the connection its boot made of each channel's first account.
_FIRST_CONNECTIONS: WeakKeyDictionary[TaiStack, dict[str, str]] = WeakKeyDictionary()


def _bridge_profile(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
    builder: Callable[[StackResources, Variants], StackConfig],
    name: str,
) -> Iterator[tuple[TaiStack, str]]:
    """Boot one bridge profile ``builder`` renders, its twilio + whatsapp outbound on their stubs, seeded with
    the bridge's keys and route table, and its accounts the root's connections; yields ``(stack, root_token)``."""
    resource_kwargs = {
        "twilio_api_base_url": fake_twilio.api_base_url,
        "whatsapp_api_base_url": fake_whatsapp.api_base_url,
        **connector_keys(),
    }
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp(name),
        builder,
        functools.partial(seed_bridge_authz, infra),
        resource_kwargs=resource_kwargs,
    ) as (stack, root_token):
        api = stack.api(port=stack.port_a)
        _FIRST_CONNECTIONS[stack] = asyncio.run(connect_channel_accounts(api, _BRIDGE_ACCOUNTS))
        yield stack, root_token


def _media_bridge_profile(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    vendors: tuple[FakeTelegram, FakeSlack, FakeTwilio, FakeWhatsApp],
    builder: Callable[[StackResources, Variants], StackConfig],
    name: str,
) -> Iterator[tuple[TaiStack, str]]:
    """Boot one media-bridge profile ``builder`` renders, its four vendor channels' outbound on their stubs,
    seeded as :func:`_bridge_profile`; yields ``(stack, root_token)``."""
    fake_telegram, fake_slack, fake_twilio, fake_whatsapp = vendors
    resource_kwargs = {
        "telegram_api_base_url": fake_telegram.api_base_url,
        "slack_api_base_url": fake_slack.api_base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
        "whatsapp_api_base_url": fake_whatsapp.api_base_url,
        **connector_keys(),
    }
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp(name),
        builder,
        functools.partial(seed_bridge_authz, infra),
        resource_kwargs=resource_kwargs,
    ) as (stack, root_token):
        api = stack.api(port=stack.port_a)
        _FIRST_CONNECTIONS[stack] = asyncio.run(connect_channel_accounts(api, _MEDIA_BRIDGE_ACCOUNTS))
        yield stack, root_token


@pytest.fixture(scope="module")
def bridge_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The messaging-bridge profile, yielding ``(stack, root_token)``.

    REPLICAS + backend + metrics, access control ON, the redis conversations backend, the
    memory checkpoint provider, the twilio + whatsapp + web channel plugins (twilio/whatsapp
    outbound pointed at their in-process stubs; web has no vendor — its public chat routes ARE
    the medium), and the fake agent kind, whose session's turn answers its input's text back.
    Seeded BEFORE boot with a root ``*`` key and a route table that
    pins the unauthenticated channel webhook routes + the readiness probes public and maps
    every other path to the ``e2e-all`` scope the root satisfies and tests mint against."""
    yield from _bridge_profile(infra, tmp_path_factory, fake_twilio, fake_whatsapp, build_bridge_stack, "bridge")


@pytest.fixture(scope="module")
def bridge_publishing_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile that publishes, yielding ``(stack, root_token)``."""
    yield from _bridge_profile(
        infra, tmp_path_factory, fake_twilio, fake_whatsapp, build_bridge_publishing_stack, "bridge-publishing"
    )


@pytest.fixture(scope="module")
def app_port() -> Iterator[Callable[[], int]]:
    """Gives a free port of the host at each call, one per lane of each published app: on the fake sandbox provider
    an app listens on the host's loopback. The ports are held until the module's tests end."""
    taken: list[int] = []

    def take() -> int:
        taken.append(ports.allocate_port())
        return taken[-1]

    yield take
    for port in taken:
        ports.release_port(port)


@pytest.fixture(scope="module")
def whatsapp_bare_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile with no WhatsApp forms key, a recipient list typed with marks and a quick probe."""
    yield from _bridge_profile(
        infra, tmp_path_factory, fake_twilio, fake_whatsapp, build_whatsapp_bare_stack, "whatsapp-bare"
    )


@pytest.fixture(scope="module")
def whatsapp_bare_default_accounts(whatsapp_bare_stack: tuple[TaiStack, str]) -> None:
    """Each vendor channel of ``whatsapp_bare_stack`` sends from its first account where a send names no sender."""
    _name_the_first_accounts_default(whatsapp_bare_stack[0])


def _name_the_first_accounts_default(stack: TaiStack) -> None:
    asyncio.run(name_default_connections(stack.api(port=stack.port_a), _FIRST_CONNECTIONS[stack]))


@pytest.fixture(scope="module")
def bridge_default_accounts(bridge_stack: tuple[TaiStack, str]) -> None:
    """Each vendor channel of ``bridge_stack`` sends from its first account where a send names no sender."""
    _name_the_first_accounts_default(bridge_stack[0])


@pytest.fixture(scope="module")
def working_signal_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile carrying the working-signal counting stub channels, default refresh
    ceiling — the stop-at-first-send, opt-out, and api-door legs."""
    yield from _bridge_profile(
        infra, tmp_path_factory, fake_twilio, fake_whatsapp, build_working_signal_stack, "working-signal"
    )


@pytest.fixture(scope="module")
def working_signal_capped_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The working-signal profile with a LOW refresh ceiling — the ceiling-caps-the-count leg."""
    yield from _bridge_profile(
        infra,
        tmp_path_factory,
        fake_twilio,
        fake_whatsapp,
        build_working_signal_capped_stack,
        "working-signal-capped",
    )


@pytest.fixture(scope="module")
def media_bridge_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_telegram: FakeTelegram,
    fake_slack: FakeSlack,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile carrying all four vendor channels, yielding ``(stack, root_token)``.

    Same as ``bridge_stack`` (REPLICAS + backend + metrics, access control ON, the redis
    conversations backend, the hooks manager) with the telegram + slack channel plugins added,
    so the inbound-media bridge suite drives every channel's media inbound to a turn and the
    unsupported-inbound suite observes the reply + the ``conversations_inbound_rejected`` event on
    every channel. Seeded before boot with a root ``*`` key and the bridge route table (the shared
    ``/api/channels/*`` public rule covers the telegram + slack inbound doors), exactly as
    ``bridge_stack``."""
    vendors = (fake_telegram, fake_slack, fake_twilio, fake_whatsapp)
    yield from _media_bridge_profile(infra, tmp_path_factory, vendors, build_media_bridge_stack, "media-bridge")


@pytest.fixture(scope="module")
def media_bridge_default_accounts(media_bridge_stack: tuple[TaiStack, str]) -> None:
    """Each vendor channel of ``media_bridge_stack`` sends from its first account where a send names no sender."""
    _name_the_first_accounts_default(media_bridge_stack[0])


@pytest.fixture(scope="module")
def media_bridge_no_store_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_telegram: FakeTelegram,
    fake_slack: FakeSlack,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The media-bridge profile with NO blob provider registered, yielding ``(stack, root_token)``.

    Identical to ``media_bridge_stack`` but the ``storage_module`` is dropped, so the ingest
    chokepoint raises ``MediaStoreUnavailableError`` and the channel rejects the media with the
    ``could_not_receive`` notice + event — the store-unavailable rejection leg."""
    vendors = (fake_telegram, fake_slack, fake_twilio, fake_whatsapp)
    yield from _media_bridge_profile(
        infra, tmp_path_factory, vendors, build_media_bridge_no_store_stack, "media-bridge-nostore"
    )


@pytest.fixture(scope="module")
def web_media_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile tuned for the WEB inbound-media suite: the per-kind byte caps pinned
    small; the pending TTL and reaper cadence at the operator defaults."""
    yield from _bridge_profile(infra, tmp_path_factory, fake_twilio, fake_whatsapp, build_web_media_stack, "web-media")


@pytest.fixture(scope="module")
def web_media_expiry_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The web-media profile with a SHORT pending-upload TTL and a low reaper cadence — the
    unreferenced-upload expiry leg, kept off the shared profile so no upload-then-send leg races
    the reaper."""
    yield from _bridge_profile(
        infra,
        tmp_path_factory,
        fake_twilio,
        fake_whatsapp,
        build_web_media_expiry_stack,
        "web-media-expiry",
    )


@pytest.fixture(scope="module")
def web_media_no_store_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The web-media profile with NO blob provider registered, so the ingest chokepoint raises
    ``MediaStoreUnavailableError`` and the upload door answers 503 ``media_store_unavailable`` —
    the upload store-unavailable leg."""
    yield from _bridge_profile(
        infra,
        tmp_path_factory,
        fake_twilio,
        fake_whatsapp,
        build_web_media_no_store_stack,
        "web-media-nostore",
    )


async def _share_the_stripe_connection(stack: TaiStack) -> None:
    root = stack.api(port=stack.port_a)
    _, sharer = await signed_in_member(stack, root, "{}-stripe".format, role="admin")
    await connect_shared(sharer, STRIPE_CONNECTOR, "secret_key", stripe_connection_fields())


@pytest.fixture(scope="module")
def stripe_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    fake_stripe: FakeStripe,
) -> Iterator[tuple[TaiStack, str]]:
    """The Stripe payments profile, yielding ``(stack, root_token)``.

    REPLICAS + access control ON, no backend/metrics, the stripe verifier + the stripe
    tools + the ask_external extension. The payment secrets/coordinates ride in as
    resources — the webhook-signing secret the test holds and signs with, the one
    bridge-callback secret both the door and the bridge read, the FakeStripe origin the
    tools' ``STRIPE_API_BASE`` points at, and the stack's connector keys. Seeded BEFORE
    boot with a root ``*`` key and a route table; the webhook ingress, the callback
    route and the readiness probes are public by their own ``authed=False`` declaration
    and need no row, exactly as ``bridge_stack``. After boot an administrator signed in makes
    the ``stripe`` connection and shares it with the deployment, so every principal a case
    acts as — the root, a hook's ``runs_as`` key — is handed its key."""
    resource_kwargs = {
        "stripe_webhook_secret": secrets.token_hex(16),
        "bridge_callback_secret": secrets.token_hex(16),
        "stripe_stub_base": fake_stripe.api_base_url,
        **connector_keys(),
    }
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp("notifications"),
        build_stripe_stack,
        functools.partial(seed_stripe_authz, infra),
        resource_kwargs=resource_kwargs,
    ) as (stack, root_token):
        asyncio.run(_share_the_stripe_connection(stack))
        yield stack, root_token


@pytest.fixture(scope="module")
def schedule_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """REPLICAS backend stack carrying the ``schedule_task`` probe branch + the
    backend's scheduler process — the scheduling spec's home, held apart from the
    reload-heavy shared ``replicas`` profile (see ``build_schedule_stack`` for the
    celery prefork-restart limitation that motivates the split)."""
    yield from _boot(infra, tmp_path_factory.mktemp("schedule"), build_schedule_stack)


@pytest.fixture(scope="module")
def doors_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """Every router module over a backend with its scheduler, access control off, the stub channel
    and the fixture plugin's owned kinds registered — every door declared and fired, every owned
    kind served, each act bound as the ``deployment`` principal."""
    yield from _boot(infra, tmp_path_factory.mktemp("doors"), build_doors_stack)


@pytest.fixture(scope="module")
def access_controlled_doors_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The doors stack with access control ON, its stack token the seeded root key — each door's
    acting principal under a key, and the ownership rule with a key acting."""
    yield from _boot(infra, tmp_path_factory.mktemp("gated-doors"), build_access_controlled_doors_stack, seed_auth=True)


@pytest.fixture(scope="session")
def seams_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """MULTIWORKER(1) + backend stack carrying the seams fixture (preset seed + rename
    referee + invocation probe) plus the ``schedule_task`` probe branch and the undeclared
    parking probe's ``chain`` branch — the home of the rename-integrity referee legs, the
    invocation-seam legs and the undeclared-park refusal legs. Session-scoped so the two
    read-only referee/invocation suites share ONE boot (each creates uniquely-named
    resources); the seed-lifecycle legs boot their own store-backed / store-off stacks
    through ``fresh_stack``."""
    yield from _boot(infra, tmp_path_factory.mktemp("seams"), build_seams_stack)


@pytest.fixture(scope="module")
def agents_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from _boot(infra, tmp_path_factory.mktemp("agents"), build_agents_stack)


@pytest.fixture(scope="module")
def route_park_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[TaiStack, str]]:
    """The route-park profile (``build_route_park_stack``), yielding ``(stack, root_token)``: its web
    route doors park caller asks in-process.

    Seeded before boot exactly like ``bridge_stack`` (access control is ON here too)."""
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp("route-park"),
        build_route_park_stack,
        functools.partial(seed_bridge_authz, infra),
    ) as booted:
        yield booted


@pytest.fixture(scope="module")
def connections_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    resource_kwargs = {
        "idp_base_url": oauth_idp.base_url,
        **connector_keys(),
    }
    yield from _boot(
        infra, tmp_path_factory.mktemp("connections"), build_connections_stack, resource_kwargs=resource_kwargs
    )


@pytest.fixture(scope="module")
def oauth_mcp_profile_server() -> Iterator[OAuthMcpServer]:
    """The OAuth MCP fixture the discovered-servers profile's fixture items are installed over."""
    yield from started(OAuthMcpServer())


@pytest.fixture(scope="module")
def discovered_connectors_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_mcp_profile_server: OAuthMcpServer
) -> Iterator[TaiStack]:
    """REPLICAS with access control ON and people signing in: connectors over the OAuth MCP fixture."""
    resource_kwargs = {
        "oauth_mcp_base_url": oauth_mcp_profile_server.base_url,
        **connector_keys(),
    }
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("discovered-connectors"),
        build_discovered_connectors_stack,
        resource_kwargs=resource_kwargs,
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def shipped_connectors_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The stack installing the four shipped OAuth connector items (google, atlassian,
    slack, github), their connectors written into the manifest ``connectors`` field."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("shipped-connectors"),
        build_shipped_connectors_stack,
        resource_kwargs=connector_keys(),
    )


def _seed_postgres_mcp_probe(resources: StackResources) -> None:
    """Create the probe relation + one known row in the stack's service database. The dynamic
    Postgres MCP child introspects the LIVE schema at startup, so the table must exist BEFORE
    the stack boots (and thus before the mount's child launches) for its CRUD tools to be
    generated and discovered — the seed row is what the round-trip test reads back."""
    table = sql.Identifier(POSTGRES_MCP_PROBE_SCHEMA, POSTGRES_MCP_PROBE_TABLE)
    with (
        connect_service_postgres(resources) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(sql.SQL("CREATE TABLE {} (id bigserial PRIMARY KEY, name text NOT NULL)").format(table))
        cur.execute(sql.SQL("INSERT INTO {} (name) VALUES (%s)").format(table), (POSTGRES_MCP_PROBE_ROW_NAME,))
        conn.commit()


@pytest.fixture(scope="module")
def postgres_mcp_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The stack mounting the dynamic Postgres MCP server (``tai42-mcp-dynamic-postgres``) as a stdio
    child over the manifest ``mcp`` seam, exposing its generated per-table CRUD tools through
    the harness. The child connects to the stack's own empty service database, created and dropped with
    the stack; a known probe table is seeded there BEFORE boot (the child introspects the schema at
    startup), so the mount discovers its tools when the app comes up."""
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp("postgres-mcp"),
        build_postgres_mcp_stack,
        _seed_postgres_mcp_probe,
        allocate_service_pg_db=True,
    ) as (stack, _):
        yield stack


@pytest.fixture(scope="module")
def extensions_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """MULTIWORKER(1) stack loading the cache/chain/monitor/ask_external tool
    extensions with the fixture monitoring backend — the tool-extension coverage
    home."""
    yield from _boot(infra, tmp_path_factory.mktemp("extensions"), build_extensions_stack)


@pytest.fixture(scope="module")
def memory_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """MULTIWORKER(2) stack with the chain extension over the document probe, every process
    on the deployment's allocator environment — the memory suite's home."""
    yield from _boot(infra, tmp_path_factory.mktemp("memory"), build_memory_stack)


@pytest.fixture(scope="module")
def monitoring_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub) -> Iterator[TaiStack]:
    # The compose monitoring profile's coordinates, and the scripted model a model call asks.
    resource_kwargs = {**compose_monitoring_resources(os.environ), "llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra, tmp_path_factory.mktemp("monitoring"), build_monitoring_stack, resource_kwargs=resource_kwargs
    )


@pytest.fixture(scope="module")
def dead_collector_monitoring_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The monitoring stack exporting to an address nothing listens on: every export fails."""
    resource_kwargs = {
        **compose_monitoring_resources(os.environ),
        "otel_traces_endpoint": "http://127.0.0.1:9/v1/traces",
    }
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("monitoring-dead-collector"),
        build_dead_collector_monitoring_stack,
        resource_kwargs=resource_kwargs,
    )


@pytest.fixture(scope="module")
def projection_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The operations-projection profile (auth OFF): a booted stack whose management
    tools come from operation projection, not builtin modules — the default-enabled
    ``api_tools`` surface the projection-chain spec inspects."""
    yield from _boot(infra, tmp_path_factory.mktemp("projection"), build_projection_stack)


@pytest.fixture(scope="module")
def projection_authz_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[TaiStack, str, str]]:
    """The projection AUTHZ profile (access control ON), yielding
    ``(stack, root_token, limited_token)``. The route table + the two principals are
    seeded BEFORE boot (readiness probes are denied until the table pins them
    public), exactly as ``boot_stack``'s bootstrap seed runs pre-boot."""
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp("projection-authz"),
        build_projection_authz_stack,
        functools.partial(seed_projection_authz, infra),
    ) as (stack, (root_token, limited_token)):
        yield stack, root_token, limited_token


@pytest.fixture(scope="module")
def admin_bypass_authz_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[TaiStack, str, str]]:
    """The access-control admin-bypass profile (access control ON), yielding
    ``(stack, admin_token, scoped_token)``. Reuses the projection-authz manifest (auth
    ON, ``/api/tools`` + ``/api/manifest`` mounted) but ``seed_admin_bypass_authz`` seeds
    a DELIBERATELY PARTIAL route table (no catch-all) that leaves ``/api/tools`` unmapped
    — so the middleware's CASE-A super-admin carve-out is exercised on a real route, the
    one path no catch-all-seeding stack can reach. Seeded BEFORE boot (readiness probes
    are denied until the table pins them public), exactly as ``projection_authz_stack``."""
    with boot_seeded_stack(
        infra,
        tmp_path_factory.mktemp("admin-bypass-authz"),
        build_projection_authz_stack,
        functools.partial(seed_admin_bypass_authz, infra),
    ) as (stack, (admin_token, scoped_token)):
        yield stack, admin_token, scoped_token


# ---- sandbox / agent-implementation stacks ------------------------------


@pytest.fixture(scope="module")
def sandbox_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """MULTIWORKER(1), no backend — the deterministic sandbox-kind surface over the process-based
    fake provider (the ``e2e_sandbox_probe`` + ``sandbox_exec`` doors, the kit conformance through
    the running SUT). Single worker, so every probe call lands on the worker holding its session."""
    yield from _boot(infra, tmp_path_factory.mktemp("sandbox"), build_sandbox_stack)


@pytest.fixture(scope="module")
def sandbox_local_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """MULTIWORKER(1), no backend — the REAL ``sandbox-local`` provider (a namespace per session on
    the host over host-directory disks, no docker). The sandbox-kind doors against the real provider."""
    yield from _boot(infra, tmp_path_factory.mktemp("sandbox-local"), build_sandbox_local_stack)


@pytest.fixture(scope="module")
def sandbox_local_claude_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack with the ``claude_code`` kind over the ``sandbox-local`` provider: a session runs the
    real engine on its owner's connection, and under ``TAI_E2E_REAL=claude_agent`` on the Anthropic key. Its
    connections are made over random connector keys. Seeded with a root key (``seed_auth=True``)."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("sandbox-local-claude"),
        build_sandbox_local_claude_stack,
        resource_kwargs=connector_keys(),
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def claude_agent_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub, refusing_proxy: RefusingProxy
) -> Iterator[TaiStack]:
    """The sessions stack with the ``claude_code`` kind over the fake sandbox provider: the engine and Claude Code
    run as they ship, their model calls answered by ``llm_stub``, which a case scripts, and every other call refused
    by ``refusing_proxy``. Under ``TAI_E2E_REAL=claude_agent`` the model calls reach Anthropic, on the Anthropic key.
    Its connections are made over random connector keys. Seeded with a root key (``seed_auth=True``)."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("claude-agent"),
        build_claude_agent_stack,
        resource_kwargs={
            **connector_keys(),
            "anthropic_base_url": llm_stub.root_url,
            "refusing_proxy_url": refusing_proxy.url,
        },
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def claude_gateway_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack with the ``claude_code`` kind over the fake sandbox provider, the real engine reaching its
    model through a gateway. Real legs only. Seeded with a root key (``seed_auth=True``)."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("claude-gateway"),
        build_claude_gateway_stack,
        resource_kwargs=connector_keys(),
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def claude_docker_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack with the ``claude_code`` kind over the docker sandbox provider, the real engine run on the
    published image, the limits doors mounted. Real legs only. Seeded with a root key (``seed_auth=True``)."""
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("claude-docker"),
        build_claude_docker_stack,
        resource_kwargs=connector_keys(),
        seed_auth=True,
    )
