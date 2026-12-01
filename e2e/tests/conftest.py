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
import base64
import os
import secrets
from collections.abc import Callable, Iterator

import psycopg
import pytest
from psycopg import sql

from tai42_e2e import Infra, StackResources, diagnostics
from tai42_e2e.booting import allocate_and_build, boot_stack
from tai42_e2e.channel_stubs import FakeSlack, FakeTelegram, FakeTwilio, FakeWhatsApp
from tai42_e2e.connections import connect_shared
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import (
    POSTGRES_MCP_PROBE_ROW_NAME,
    POSTGRES_MCP_PROBE_SCHEMA,
    POSTGRES_MCP_PROBE_TABLE,
    STRIPE_CONNECTOR,
    build_access_controlled_doors_stack,
    build_accounts_fresh_stack,
    build_accounts_stack,
    build_agent_async_park_stack,
    build_agent_route_park_stack,
    build_agents_redis_stack,
    build_agents_stack,
    build_api_router_stack,
    build_async_park_authz_stack,
    build_async_park_stack,
    build_auth_stack,
    build_bare_stack,
    build_bridge_stack,
    build_caller_cap_stack,
    build_caller_stack,
    build_caller_sweep_stack,
    build_channel_stack,
    build_claude_agent_stack,
    build_connections_stack,
    build_core_stack,
    build_dead_collector_monitoring_stack,
    build_deep_agent_durable_stack,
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
    build_postgres_mcp_stack,
    build_projection_authz_stack,
    build_projection_stack,
    build_recycle_stack,
    build_replicas_stack,
    build_runs_scope_stack,
    build_sandbox_local_claude_stack,
    build_sandbox_local_deep_stack,
    build_sandbox_local_stack,
    build_sandbox_stack,
    build_schedule_stack,
    build_seams_stack,
    build_sessions_clock_stack,
    build_sessions_retention_stack,
    build_sessions_stack,
    build_sessions_takeover_stack,
    build_setup_stack,
    build_shipped_connectors_stack,
    build_sse_auth_stack,
    build_stripe_stack,
    build_web_media_expiry_stack,
    build_web_media_no_store_stack,
    build_web_media_stack,
    build_working_signal_capped_stack,
    build_working_signal_stack,
    stripe_connection_fields,
)
from tai42_e2e.manifests.monitoring import compose_monitoring_resources
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.pytest_plugin import gated_collect_ignore
from tai42_e2e.recording_proxy import RecordingConnectProxy, TargetServer
from tai42_e2e.seeding import (
    seed_admin_bypass_authz,
    seed_bridge_authz,
    seed_projection_authz,
    seed_stripe_authz,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.stripe_stub import FakeStripe
from tai42_e2e.topology import StackConfig
from tai42_e2e.variants import Variants
from tai42_e2e_fixtures.oauth_mcp_server import OAuthMcpServer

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
    stub = LlmStub()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


@pytest.fixture(scope="session")
def target_server() -> Iterator[TargetServer]:
    server = TargetServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(scope="session")
def connect_proxy() -> Iterator[RecordingConnectProxy]:
    proxy = RecordingConnectProxy()
    proxy.start()
    try:
        yield proxy
    finally:
        proxy.stop()


@pytest.fixture(scope="session")
def oauth_idp() -> Iterator[OAuthIdp]:
    idp = OAuthIdp()
    idp.start()
    try:
        yield idp
    finally:
        idp.stop()


@pytest.fixture(scope="session")
def fake_telegram() -> Iterator[FakeTelegram]:
    """In-process recording stub of the Telegram Bot API (the channel profile's
    ``CHANNEL_TELEGRAM_API_BASE_URL`` target). Session-scoped like the other net
    fixtures; the channel test modules reset it per test and filter by ``uniq``."""
    stub = FakeTelegram()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


@pytest.fixture(scope="session")
def fake_slack() -> Iterator[FakeSlack]:
    """In-process recording stub of the Slack Web + Events API."""
    stub = FakeSlack()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


@pytest.fixture(scope="session")
def fake_twilio() -> Iterator[FakeTwilio]:
    """In-process recording stub of the Twilio REST Messages API."""
    stub = FakeTwilio()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


@pytest.fixture(scope="session")
def fake_whatsapp() -> Iterator[FakeWhatsApp]:
    """In-process recording stub of the Meta WhatsApp (Graph) API."""
    stub = FakeWhatsApp()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


@pytest.fixture(scope="session")
def fake_stripe() -> Iterator[FakeStripe]:
    """In-process recording stub of Stripe's Checkout Session REST API (the payments
    stack's ``STRIPE_API_BASE`` target). Session-scoped like the other net fixtures; the
    payment test module resets it between its two tests."""
    stub = FakeStripe()
    stub.start()
    try:
        yield stub
    finally:
        stub.stop()


# ---- resource allocation + stack boot ----------------------------------

# The allocate-build-boot orchestration lives in the harness library so a per-suite
# conftest can reuse it without a cross-conftest import. Aliased to the private names the
# fixtures below call.
_allocate_and_build = allocate_and_build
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
def recycle_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub) -> Iterator[TaiStack]:
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(infra, tmp_path_factory.mktemp("recycle"), build_recycle_stack, resource_kwargs=resource_kwargs)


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

    The setup door is ONE-SHOT (409 once a principal exists) and its per-IP throttle keys
    on the shared loopback peer, so a scenario that initializes or floods the gate needs a
    pristine deployment of its OWN — a module-scoped stack would leak that state to the next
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
        "connectors_kek": base64.b64encode(secrets.token_bytes(32)).decode(),
        "connectors_state_hmac_key": base64.b64encode(secrets.token_bytes(32)).decode(),
    }
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("sessions"),
        build_sessions_stack,
        resource_kwargs=resource_kwargs,
        seed_auth=True,
    )


@pytest.fixture(scope="module")
def sessions_takeover_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack whose holders' leases lapse and are taken over by the walk within seconds."""
    yield from _boot(infra, tmp_path_factory.mktemp("sessions-takeover"), build_sessions_takeover_stack, seed_auth=True)


@pytest.fixture(scope="module")
def sessions_clock_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The sessions stack whose sessions sleep and expire within seconds, its walk every second."""
    yield from _boot(infra, tmp_path_factory.mktemp("sessions-clock"), build_sessions_clock_stack, seed_auth=True)


@pytest.fixture(scope="module")
def sessions_retention_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The clock stack whose ended sessions are removed within seconds of their end."""
    yield from _boot(
        infra, tmp_path_factory.mktemp("sessions-retention"), build_sessions_retention_stack, seed_auth=True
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
    ``tai-sess-`` sessions and ``sk-`` keys against one deployment. Seeded with a
    root key like ``auth_stack``."""
    yield from _boot(infra, tmp_path_factory.mktemp("accounts"), build_accounts_stack, seed_auth=True)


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
    stub; web has no vendor, so its own public routes are the medium."""
    resource_kwargs = {
        "telegram_api_base_url": fake_telegram.api_base_url,
        "slack_api_base_url": fake_slack.api_base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
    }
    yield from _boot(infra, tmp_path_factory.mktemp("channel"), build_channel_stack, resource_kwargs=resource_kwargs)


@pytest.fixture(scope="module")
def bridge_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The messaging-bridge profile, yielding ``(stack, root_token)``.

    REPLICAS + backend + metrics, access control ON, the redis conversations backend, the
    memory checkpoint provider, the twilio + whatsapp + web channel plugins (twilio/whatsapp
    outbound pointed at their in-process stubs; web has no vendor — its public chat routes ARE
    the medium), and the ``tools_agent`` + ``langchain_deep_agent`` agents on
    the scripted LLM stub. Seeded BEFORE boot with a root ``*`` key and a route table that
    pins the unauthenticated channel webhook routes + the readiness probes public and maps
    every other path to the ``e2e-all`` scope the root satisfies and tests mint against."""
    resource_kwargs = {
        "llm_base_url": llm_stub.base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
        "whatsapp_api_base_url": fake_whatsapp.api_base_url,
    }
    root = tmp_path_factory.mktemp("bridge")
    resources, config = _allocate_and_build(infra, root, build_bridge_stack, resource_kwargs, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token = seed_bridge_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    # The access-controlled stack fences its MCP and API surfaces, so the stack's own clients
    # (``stack.mcp`` / ``stack.api`` with the stack token) carry the root token.
    stack.auth_token = root_token
    with stack, diagnostics.track(stack):
        yield stack, root_token


def _working_signal_profile(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
    builder: Callable[[StackResources, Variants], StackConfig],
    name: str,
) -> Iterator[tuple[TaiStack, str]]:
    """Boot one working-signal profile, yielding ``(stack, root_token)``.

    Same as ``bridge_stack`` (REPLICAS + backend + metrics, access control ON, the redis
    conversations backend the bridged turn accepts into) with the counting stub channels added by
    ``builder``. Seeded before boot with a root ``*`` key and the bridge route table, exactly as
    ``bridge_stack``."""
    resource_kwargs = {
        "llm_base_url": llm_stub.base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
        "whatsapp_api_base_url": fake_whatsapp.api_base_url,
    }
    root = tmp_path_factory.mktemp(name)
    resources, config = _allocate_and_build(infra, root, builder, resource_kwargs, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token = seed_bridge_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    # The access-controlled stack fences its MCP and API surfaces, so the stack's own clients
    # (``stack.mcp`` / ``stack.api`` with the stack token) carry the root token.
    stack.auth_token = root_token
    with stack, diagnostics.track(stack):
        yield stack, root_token


@pytest.fixture(scope="module")
def working_signal_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile carrying the working-signal counting stub channels, default refresh
    ceiling — the stop-at-first-send, opt-out, and api-door legs."""
    yield from _working_signal_profile(
        infra, tmp_path_factory, llm_stub, fake_twilio, fake_whatsapp, build_working_signal_stack, "working-signal"
    )


@pytest.fixture(scope="module")
def working_signal_capped_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The working-signal profile with a LOW refresh ceiling — the ceiling-caps-the-count leg."""
    yield from _working_signal_profile(
        infra,
        tmp_path_factory,
        llm_stub,
        fake_twilio,
        fake_whatsapp,
        build_working_signal_capped_stack,
        "working-signal-capped",
    )


@pytest.fixture(scope="module")
def media_bridge_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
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
    resource_kwargs = {
        "llm_base_url": llm_stub.base_url,
        "telegram_api_base_url": fake_telegram.api_base_url,
        "slack_api_base_url": fake_slack.api_base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
        "whatsapp_api_base_url": fake_whatsapp.api_base_url,
    }
    root = tmp_path_factory.mktemp("media-bridge")
    resources, config = _allocate_and_build(infra, root, build_media_bridge_stack, resource_kwargs, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token = seed_bridge_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    # The access-controlled stack fences its MCP and API surfaces, so the stack's own clients
    # (``stack.mcp`` / ``stack.api`` with the stack token) carry the root token.
    stack.auth_token = root_token
    with stack, diagnostics.track(stack):
        yield stack, root_token


@pytest.fixture(scope="module")
def media_bridge_no_store_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_telegram: FakeTelegram,
    fake_slack: FakeSlack,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The media-bridge profile with NO blob provider registered, yielding ``(stack, root_token)``.

    Identical to ``media_bridge_stack`` but the ``storage_module`` is dropped, so the ingest
    chokepoint raises ``MediaStoreUnavailableError`` and the channel rejects the media with the
    ``could_not_receive`` notice + event — the store-unavailable rejection leg."""
    resource_kwargs = {
        "llm_base_url": llm_stub.base_url,
        "telegram_api_base_url": fake_telegram.api_base_url,
        "slack_api_base_url": fake_slack.api_base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
        "whatsapp_api_base_url": fake_whatsapp.api_base_url,
    }
    root = tmp_path_factory.mktemp("media-bridge-nostore")
    resources, config = _allocate_and_build(infra, root, build_media_bridge_no_store_stack, resource_kwargs, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token = seed_bridge_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    stack.auth_token = root_token
    with stack, diagnostics.track(stack):
        yield stack, root_token


def _web_media_profile(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
    builder: Callable[[StackResources, Variants], StackConfig],
    name: str,
) -> Iterator[tuple[TaiStack, str]]:
    """Boot one web-media profile, yielding ``(stack, root_token)``.

    Same as ``bridge_stack`` (REPLICAS + backend + metrics, access control ON, the redis
    conversations backend the bridged turn accepts into, and the storage-local blob provider the
    ingest chokepoint writes through — the web channel's public chat + upload routes ARE the medium)
    with the profile's ``MEDIA_INGEST_*`` bounds pinned by ``builder``. Seeded before boot with a
    root ``*`` key and the bridge route table, exactly as ``bridge_stack``."""
    resource_kwargs = {
        "llm_base_url": llm_stub.base_url,
        "twilio_api_base_url": fake_twilio.api_base_url,
        "whatsapp_api_base_url": fake_whatsapp.api_base_url,
    }
    root = tmp_path_factory.mktemp(name)
    resources, config = _allocate_and_build(infra, root, builder, resource_kwargs, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token = seed_bridge_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    # The access-controlled stack fences its MCP and API surfaces, so the stack's own clients
    # (``stack.mcp`` / ``stack.api`` with the stack token) carry the root token.
    stack.auth_token = root_token
    with stack, diagnostics.track(stack):
        yield stack, root_token


@pytest.fixture(scope="module")
def web_media_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile tuned for the WEB inbound-media suite: the per-kind byte caps pinned
    small; the pending TTL and reaper cadence at the operator defaults."""
    yield from _web_media_profile(
        infra, tmp_path_factory, llm_stub, fake_twilio, fake_whatsapp, build_web_media_stack, "web-media"
    )


@pytest.fixture(scope="module")
def web_media_expiry_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The web-media profile with a SHORT pending-upload TTL and a low reaper cadence — the
    unreferenced-upload expiry leg, kept off the shared profile so no upload-then-send leg races
    the reaper."""
    yield from _web_media_profile(
        infra,
        tmp_path_factory,
        llm_stub,
        fake_twilio,
        fake_whatsapp,
        build_web_media_expiry_stack,
        "web-media-expiry",
    )


@pytest.fixture(scope="module")
def web_media_no_store_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
    fake_twilio: FakeTwilio,
    fake_whatsapp: FakeWhatsApp,
) -> Iterator[tuple[TaiStack, str]]:
    """The web-media profile with NO blob provider registered, so the ingest chokepoint raises
    ``MediaStoreUnavailableError`` and the upload door answers 503 ``media_store_unavailable`` —
    the upload store-unavailable leg."""
    yield from _web_media_profile(
        infra,
        tmp_path_factory,
        llm_stub,
        fake_twilio,
        fake_whatsapp,
        build_web_media_no_store_stack,
        "web-media-nostore",
    )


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
    tools' ``STRIPE_API_BASE`` points at, and the connector store's KEK (standard base64 of
    exactly 32 bytes). Seeded BEFORE boot with a root ``*`` key and a route table; the
    webhook ingress, the callback route and the readiness probes are public by their own
    ``authed=False`` declaration and need no row, exactly as ``bridge_stack``. After boot the
    root makes the ``stripe`` connection and shares it with the deployment, so every
    principal a case acts as — the root, a hook's ``runs_as`` key — is handed its key."""
    resource_kwargs = {
        "stripe_webhook_secret": secrets.token_hex(16),
        "bridge_callback_secret": secrets.token_hex(16),
        "stripe_stub_base": fake_stripe.api_base_url,
        "connectors_kek": base64.b64encode(secrets.token_bytes(32)).decode(),
    }
    root = tmp_path_factory.mktemp("notifications")
    resources, config = _allocate_and_build(infra, root, build_stripe_stack, resource_kwargs, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token = seed_stripe_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    # The access-controlled stack fences its MCP and API surfaces, so the stack's own clients
    # (``stack.mcp`` / ``stack.api`` with the stack token) carry the root token.
    stack.auth_token = root_token
    with stack, diagnostics.track(stack):
        asyncio.run(connect_shared(stack.api(port=stack.port_a), STRIPE_CONNECTOR, stripe_connection_fields()))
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
    referee + invocation probe) plus the ``schedule_task`` probe branch — the home of the
    rename-integrity referee legs and the invocation-seam legs. Session-scoped so the two
    read-only referee/invocation suites share ONE boot (each creates uniquely-named
    resources); the seed-lifecycle legs boot their own store-backed / store-off stacks
    through ``fresh_stack``."""
    yield from _boot(infra, tmp_path_factory.mktemp("seams"), build_seams_stack)


@pytest.fixture(scope="module")
def agents_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub) -> Iterator[TaiStack]:
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(infra, tmp_path_factory.mktemp("agents"), build_agents_stack, resource_kwargs=resource_kwargs)


@pytest.fixture(scope="module")
def agents_redis_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub) -> Iterator[TaiStack]:
    """REPLICAS agents stack on the production-default langgraph ``redis``
    checkpoint/store provider. Gated on the module-capable checkpoint Redis: when
    ``TAI_E2E_CHECKPOINT_REDIS_URL`` is unset the module skips with the compose
    hint (``infra.checkpoint_redis`` is None)."""
    if infra.checkpoint_redis is None:
        pytest.skip(
            "checkpoint Redis not configured; set TAI_E2E_CHECKPOINT_REDIS_URL and start "
            "`docker compose --profile agents-redis up -d`"
        )
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("agents-redis"),
        build_agents_redis_stack,
        resource_kwargs=resource_kwargs,
        allocate_checkpoint_db=True,
    )


@pytest.fixture(scope="module")
def agent_async_park_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub
) -> Iterator[TaiStack]:
    """REPLICAS agents stack on the redis checkpoint provider plus the durable agent park
    index — the AGENT async ``ask`` park lifecycle (a ``tools_agent`` run parks on A,
    resolves on B via an answer or the 1s expiry reaper). Gated on the module-capable
    checkpoint Redis, like ``agents_redis_stack``."""
    if infra.checkpoint_redis is None:
        pytest.skip(
            "checkpoint Redis not configured; set TAI_E2E_CHECKPOINT_REDIS_URL and start "
            "`docker compose --profile agents-redis up -d`"
        )
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("agent-async-park"),
        build_agent_async_park_stack,
        resource_kwargs=resource_kwargs,
        allocate_checkpoint_db=True,
    )


@pytest.fixture(scope="module")
def agent_route_park_stack(
    infra: Infra,
    tmp_path_factory: pytest.TempPathFactory,
    llm_stub: LlmStub,
) -> Iterator[tuple[TaiStack, str]]:
    """The bridge profile on DURABLE agent state, yielding ``(stack, root_token)`` — a
    conversation AGENT route whose target async-parks and delivers its resumed answer back
    through ``conversation_deliver``.

    Seeded before boot exactly like ``bridge_stack`` (access control is ON here too), and gated
    on the module-capable checkpoint Redis like ``agent_async_park_stack``: an agent run is
    park-capable only on a durable checkpoint provider."""
    if infra.checkpoint_redis is None:
        pytest.skip(
            "checkpoint Redis not configured; set TAI_E2E_CHECKPOINT_REDIS_URL and start "
            "`docker compose --profile agents-redis up -d`"
        )
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    root = tmp_path_factory.mktemp("agent-route-park")
    resources, config = _allocate_and_build(infra, root, build_agent_route_park_stack, resource_kwargs, True)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token = seed_bridge_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    # The access-controlled stack fences its MCP and API surfaces, so the stack's own clients
    # (``stack.mcp`` / ``stack.api`` with the stack token) carry the root token.
    stack.auth_token = root_token
    with stack, diagnostics.track(stack):
        yield stack, root_token


@pytest.fixture(scope="module")
def connections_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_idp: OAuthIdp
) -> Iterator[TaiStack]:
    resource_kwargs = {
        "idp_base_url": oauth_idp.base_url,
        # The connector crypto settings decode these with STANDARD base64
        # (``b64decode(validate=True)``, KEK to exactly 32 bytes), so mint padded
        # standard-base64 keys, not ``token_urlsafe`` which fails that strict decode.
        "connectors_kek": base64.b64encode(secrets.token_bytes(32)).decode(),
        "connectors_state_hmac_key": base64.b64encode(secrets.token_bytes(32)).decode(),
    }
    yield from _boot(
        infra, tmp_path_factory.mktemp("connections"), build_connections_stack, resource_kwargs=resource_kwargs
    )


@pytest.fixture(scope="module")
def oauth_mcp_profile_server() -> Iterator[OAuthMcpServer]:
    """The OAuth MCP fixture the discovered-servers profile's fixture items are installed over."""
    server = OAuthMcpServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture(scope="module")
def discovered_connectors_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, oauth_mcp_profile_server: OAuthMcpServer
) -> Iterator[TaiStack]:
    """REPLICAS with access control ON, for MCP servers installed from their address (the provider door)."""
    resource_kwargs = {
        "oauth_mcp_base_url": oauth_mcp_profile_server.base_url,
        "connectors_kek": base64.b64encode(secrets.token_bytes(32)).decode(),
        "connectors_state_hmac_key": base64.b64encode(secrets.token_bytes(32)).decode(),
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
    slack, github), their connectors written into the manifest ``connectors`` field.
    Its connector crypto reads the KEK and state-HMAC key as STANDARD base64
    (``b64decode(validate=True)``, KEK to exactly 32 bytes), so mint padded
    standard-base64 keys, not ``token_urlsafe`` which fails that strict decode."""
    resource_kwargs = {
        "connectors_kek": base64.b64encode(secrets.token_bytes(32)).decode(),
        "connectors_state_hmac_key": base64.b64encode(secrets.token_bytes(32)).decode(),
    }
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("shipped-connectors"),
        build_shipped_connectors_stack,
        resource_kwargs=resource_kwargs,
    )


def _seed_postgres_mcp_probe(resources: StackResources) -> None:
    """Create the probe relation + one known row in the stack's Postgres clone. The dynamic
    Postgres MCP child introspects the LIVE schema at startup, so the table must exist BEFORE
    the stack boots (and thus before the mount's child launches) for its CRUD tools to be
    generated and discovered — the seed row is what the round-trip test reads back."""
    table = sql.Identifier(POSTGRES_MCP_PROBE_SCHEMA, POSTGRES_MCP_PROBE_TABLE)
    with (
        psycopg.connect(
            host=resources.pg_host,
            port=resources.pg_port,
            user=resources.pg_user,
            password=resources.pg_password,
            dbname=resources.pg_db,
        ) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(sql.SQL("CREATE TABLE {} (id bigserial PRIMARY KEY, name text NOT NULL)").format(table))
        cur.execute(sql.SQL("INSERT INTO {} (name) VALUES (%s)").format(table), (POSTGRES_MCP_PROBE_ROW_NAME,))
        conn.commit()


@pytest.fixture(scope="module")
def postgres_mcp_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """The stack mounting the dynamic Postgres MCP server (``tai42-mcp-dynamic-postgres``) as a stdio
    child over the manifest ``mcp`` seam, exposing its generated per-table CRUD tools through
    the harness. A known probe table is seeded into the isolated clone BEFORE boot (the child
    introspects the schema at startup), so the mount discovers its tools when the app comes up."""
    root = tmp_path_factory.mktemp("postgres-mcp")
    resources, config = _allocate_and_build(infra, root, build_postgres_mcp_stack, None, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        _seed_postgres_mcp_probe(resources)
    except BaseException:
        stack.teardown()
        raise
    with stack, diagnostics.track(stack):
        yield stack


@pytest.fixture(scope="module")
def extensions_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """MULTIWORKER(1) stack loading the cache/chain/monitor/ask_external tool
    extensions with the fixture monitoring backend — the tool-extension coverage
    home."""
    yield from _boot(infra, tmp_path_factory.mktemp("extensions"), build_extensions_stack)


@pytest.fixture(scope="module")
def memory_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    """MULTIWORKER(2) stack with the chain extension over the document probe and its
    compute-pool children replaced every ``MEMORY_WORKER_MAX_TASKS`` jobs, every process on
    the deployment's allocator environment — the memory suite's home."""
    yield from _boot(infra, tmp_path_factory.mktemp("memory"), build_memory_stack)


@pytest.fixture(scope="module")
def monitoring_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub) -> Iterator[TaiStack]:
    # The compose monitoring profile's coordinates, plus the scripted LLM stub the
    # reference agent's run drives.
    resource_kwargs = {**compose_monitoring_resources(os.environ), "llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra, tmp_path_factory.mktemp("monitoring"), build_monitoring_stack, resource_kwargs=resource_kwargs
    )


@pytest.fixture(scope="module")
def dead_collector_monitoring_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub
) -> Iterator[TaiStack]:
    """The monitoring stack exporting to an address nothing listens on: every export fails."""
    resource_kwargs = {
        **compose_monitoring_resources(os.environ),
        "otel_traces_endpoint": "http://127.0.0.1:9/v1/traces",
        "llm_base_url": llm_stub.base_url,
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
    root = tmp_path_factory.mktemp("projection-authz")
    resources, config = _allocate_and_build(infra, root, build_projection_authz_stack, None, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        root_token, limited_token = seed_projection_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    with stack:
        stack.auth_token = root_token
        with diagnostics.track(stack):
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
    root = tmp_path_factory.mktemp("admin-bypass-authz")
    resources, config = _allocate_and_build(infra, root, build_projection_authz_stack, None, False)
    stack = TaiStack(config, infra, resources, root)
    try:
        admin_token, scoped_token = seed_admin_bypass_authz(infra, resources)
    except BaseException:
        stack.teardown()
        raise
    with stack:
        stack.auth_token = admin_token
        with diagnostics.track(stack):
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
    """MULTIWORKER(1), no backend — the REAL direct/host ``sandbox-local`` provider (host-subprocess
    exec, host-dir workspaces, no docker). The sandbox-kind doors against the real provider."""
    yield from _boot(infra, tmp_path_factory.mktemp("sandbox-local"), build_sandbox_local_stack)


@pytest.fixture(scope="module")
def sandbox_local_deep_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub
) -> Iterator[TaiStack]:
    """The ``sandbox-local`` provider plus the ``langchain_deep_agent`` entry — the deep agent runs
    end to end under the direct/host provider on the scripted LLM stub (deterministic)."""
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("sandbox-local-deep"),
        build_sandbox_local_deep_stack,
        resource_kwargs=resource_kwargs,
    )


@pytest.fixture(scope="module")
def sandbox_local_claude_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub
) -> Iterator[TaiStack]:
    """The ``sandbox-local`` provider plus the ``claude_code`` entry — the direct-mode claude leg,
    which runs its one real turn only under TAI_E2E_REAL (gated on ``ANTHROPIC_API_KEY``)."""
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("sandbox-local-claude"),
        build_sandbox_local_claude_stack,
        resource_kwargs=resource_kwargs,
    )


@pytest.fixture(scope="module")
def claude_agent_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub) -> Iterator[TaiStack]:
    """MULTIWORKER(1), no backend — the ``claude_code`` agent over the process-based fake sandbox,
    with the fixture monitoring backend for the attribution/cost leg. A scripted runner is selected
    per test via ``SANDBOX_FAKE_RUNNER``; the real leg (``TAI_E2E_REAL=claude_agent``) runs the real
    materialized payload instead."""
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra, tmp_path_factory.mktemp("claude-agent"), build_claude_agent_stack, resource_kwargs=resource_kwargs
    )


@pytest.fixture
def checkpoint_redis_configured(infra: Infra) -> None:
    """Skip, with the compose hint, a test that boots its own stack on the module-capable checkpoint
    Redis (``fresh_stack(..., allocate_checkpoint_db=True)``) when that Redis is not configured, the
    same gate the checkpoint-Redis stack fixtures apply."""
    if infra.checkpoint_redis is None:
        pytest.skip(
            "checkpoint Redis not configured; set TAI_E2E_CHECKPOINT_REDIS_URL and start "
            "`docker compose --profile agents-redis up -d`"
        )


@pytest.fixture(scope="module")
def deep_agent_durable_stack(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub
) -> Iterator[TaiStack]:
    """REPLICAS + redis checkpoint + fake persistent sandbox — the ``langchain_deep_agent`` durable
    parity home (workspace-survives-turn, cross-worker resume, the per-workspace lease). Gated on
    the module-capable checkpoint Redis, like ``agent_async_park_stack``."""
    if infra.checkpoint_redis is None:
        pytest.skip(
            "checkpoint Redis not configured; set TAI_E2E_CHECKPOINT_REDIS_URL and start "
            "`docker compose --profile agents-redis up -d`"
        )
    resource_kwargs = {"llm_base_url": llm_stub.base_url}
    yield from _boot(
        infra,
        tmp_path_factory.mktemp("deep-agent-durable"),
        build_deep_agent_durable_stack,
        resource_kwargs=resource_kwargs,
        allocate_checkpoint_db=True,
    )
