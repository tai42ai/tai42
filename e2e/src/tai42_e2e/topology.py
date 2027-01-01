"""Frozen descriptions of a stack — its shape, rendered manifest, feature env,
per-stack resources — plus the shared session-scoped infra, its admin clients and the
release of a stack's resources through them.

:class:`StackConfig` profiles live in :mod:`tai42_e2e.manifests`; a booted
:class:`~tai42_e2e.stack.TaiStack` consumes a config + :class:`Infra` +
:class:`StackResources`."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from tai42_e2e.pg import PostgresAdmin
    from tai42_e2e.redisx import RedisAdmin
    from tai42_e2e.settings import HarnessSettings
    from tai42_e2e.target import Target
    from tai42_e2e.variants import BrokerLease, Variants


class InfraUnavailableError(RuntimeError):
    """The shared infra (Redis / Postgres / a backend's broker) could not be
    reached, or a variant selection is unknown; carries the compose hint. Raised
    at session start so a misconfiguration fails loudly, never cryptically
    mid-suite."""


class Topology(enum.Enum):
    """How the ``tai serve`` fleet is shaped.

    ``MULTIWORKER`` is one master with ``--workers N`` on one port (shared
    run-id + mmap dir) — the model the metrics round-trip and import-order
    probes need. ``REPLICAS`` is two ``--workers 1`` masters on two ports
    (shared config/Redis/PG, per-replica metrics dirs) — deterministic A/B
    addressing for every cross-worker and Redis-contention test."""

    MULTIWORKER = "multiworker"
    REPLICAS = "replicas"


@dataclass(frozen=True)
class Infra:
    """Shared, session-scoped services and their admin clients, plus the one
    variant set this process runs under (resolved once at ``connect_infra``)."""

    settings: HarnessSettings
    redis: RedisAdmin
    pg: PostgresAdmin
    variants: Variants
    # The module-capable checkpoint Redis admin (RediSearch + RedisJSON), present
    # only when ``TAI_E2E_CHECKPOINT_REDIS_URL`` is set; a stack that needs the
    # langgraph redis checkpoint allocates its own logical DB here.
    checkpoint_redis: RedisAdmin | None = None
    # The running stack this process drives instead of building stacks, or ``None``.
    # With a target the admin clients above are never connected.
    target: Target | None = None


@dataclass(frozen=True)
class StackResources:
    """The per-stack coordinates a manifest/env builder needs: the allocated
    Redis logical DB, the Postgres database name, the on-disk storage root, and
    optional harness-server URLs the SUT points at."""

    redis_idx: int
    redis_url: str
    probe_redis_url: str
    pg_host: str
    pg_port: int
    pg_user: str
    pg_password: str
    pg_db: str
    storage_root: str
    # The app-owned worker bus coordinates. The bus Redis is reached through its
    # OWN endpoint (independent of ``redis_url``, so a bus-outage scenario can sever
    # the bus without severing auth/feature stores), and the namespace is unique
    # per stack (bus pub/sub channels + presence keys are server-global — the
    # per-stack logical-db isolation does NOT isolate them). Always filled by
    # ``allocate_resources``; the empty defaults exist only for the manifest-render
    # sentinels that never boot a bus.
    bus_redis_url: str = ""
    bus_namespace: str = ""
    # The per-stack broker: the celery variant's isolated vhost AMQP URL and the
    # lease that reaps it in teardown. ``None`` for backends that ride on Redis.
    broker_url: str | None = None
    broker_lease: BrokerLease | None = None
    # The per-stack logical DB on the module-capable checkpoint Redis (the
    # langgraph redis checkpoint provider's home). ``None`` on every stack
    # that runs the in-process ``memory`` provider instead.
    checkpoint_redis_idx: int | None = None
    checkpoint_redis_url: str | None = None
    # An empty database of its own on the stack's Postgres server, for a service the
    # stack runs that owns or introspects its whole schema; ``None`` on every other stack.
    service_pg_db: str | None = None
    llm_base_url: str | None = None
    # The scripted model server's root on the Anthropic Messages wire, a stack's ``ANTHROPIC_BASE_URL``.
    anthropic_base_url: str | None = None
    # The harness's refusing proxy, which the fake sandbox gives each command of the headless ``claude_code`` set.
    refusing_proxy_url: str | None = None
    gh_webhook_secret: str | None = None
    # The Stripe integration profile's three coordinates. ``stripe_webhook_secret`` is the
    # HMAC secret the topic's ``stripe`` verifier reads and the test signs deliveries with
    # (held test-side, so it cannot be minted inside the manifest builder the way a
    # channel verify-token is). ``bridge_callback_secret`` is the one value BOTH the
    # callback door's ``shared_secret`` verifier and the bridge tool read. ``stripe_stub_base``
    # is the in-process ``FakeStripe`` origin the tools' ``STRIPE_API_BASE`` points at — a
    # resource because the stub's port is allocated at fixture time and the builder only
    # reads it (the two-fixture wiring ``channel_stack`` uses for its provider stubs).
    stripe_webhook_secret: str | None = None
    bridge_callback_secret: str | None = None
    stripe_stub_base: str | None = None
    # The built Studio dist the skeleton serves (STUDIO_DIST_PATH) for the
    # browser-e2e profile.
    studio_dist_path: str | None = None
    connectors_kek: str | None = None
    connectors_state_hmac_key: str | None = None
    idp_base_url: str | None = None
    # The in-process OAuth-protected MCP fixture server a hand-written discovered descriptor
    # with an env client points at; ``None`` on every other stack.
    oauth_mcp_base_url: str | None = None
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    # The OTLP/HTTP traces endpoint of the collector the monitoring stack exports to.
    otel_traces_endpoint: str | None = None
    # The in-process channel-provider stub origins the channel profile points the
    # plugins' outbound API base URLs at (``CHANNEL_<X>_API_BASE_URL``). ``None``
    # on every non-channel stack.
    telegram_api_base_url: str | None = None
    slack_api_base_url: str | None = None
    twilio_api_base_url: str | None = None
    whatsapp_api_base_url: str | None = None
    # The harness-run marketplace registry's public base URL the skeleton's
    # marketplace client points at (``MARKETPLACE_URL``), and the fixture package
    # index's origin the installer resolves wheels from (``PIP_INDEX_URL`` is
    # ``{package_index_url}/simple/``). ``None`` on every non-marketplace stack.
    marketplace_url: str | None = None
    package_index_url: str | None = None
    # The classifier vendor's root URL (no ``/v1`` path) an agent stack points at;
    # ``None`` on every stack that does not run the classify tool against the stub.
    classifier_base_url: str | None = None


def release_stack_resources(infra: Infra, resources: StackResources) -> list[str]:
    """Release an allocation: reap the broker lease, drop the stack DB and its service DB,
    and release the Redis index(es). Every release runs even where an earlier one fails; the
    failures are returned (a leaked vhost or database is a leak, as a leaked port is)."""
    errors: list[str] = []
    if resources.broker_lease is not None:
        try:
            resources.broker_lease.release()
        except Exception as exc:
            errors.append(f"release broker vhost {resources.broker_lease.vhost}: {exc!r}")
    for dbname in (resources.pg_db, resources.service_pg_db):
        if dbname is None:
            continue
        try:
            infra.pg.drop_stack_db(dbname)
        except Exception as exc:
            errors.append(f"drop database {dbname}: {exc!r}")
    if resources.checkpoint_redis_idx is not None:
        if infra.checkpoint_redis is None:
            errors.append("resources hold a checkpoint Redis DB but infra.checkpoint_redis is None (leak)")
        else:
            infra.checkpoint_redis.release_db(resources.checkpoint_redis_idx)
    infra.redis.release_db(resources.redis_idx)
    return errors


@dataclass(frozen=True)
class StackConfig:
    """A frozen description of one stack: its shape, the rendered manifest, the
    feature env map, and which optional processes to run. Profiles in
    :mod:`tai42_e2e.manifests` are named presets of this."""

    name: str
    topology: Topology
    manifest: dict
    # The DEPLOYMENT env: every key here is set in each child's process env and never
    # written to the stored ``.env``, as a container or unit file would set it. The app
    # treats a non-empty process-env key as set by the deployment: its value wins at boot
    # and at reload, and a write that sets it through the app is refused. Infrastructure
    # (store and bus URLs, paths, the tokens and keys a feature needs to boot) and the
    # after-boot port fills of ``child_env.dynamic_env`` belong here.
    env: dict[str, str]
    # Per-process DEPLOYMENT env, keyed by process name (``serve``, ``serve-a``, ``backend``,
    # ``metrics``, ...): layered over ``env`` in that one process's env only, as a deployment
    # sets a key in one service's environment and not the others'. Never written to the
    # stored ``.env``. A name the stack does not spawn fails the boot.
    process_env: dict[str, dict[str, str]] = field(default_factory=dict)
    # The STORED env seeded into ``<config>/.env`` at boot: the keys the app may change
    # through its own config doors (env writes, profile applies, backup imports). Empty on
    # every profile, so the store starts empty as on a fresh deployment and each test
    # writes the keys it changes; a test that models a hand edit of the store sets it here
    # and re-renders with ``child_env.render_env_file``.
    stored_env: dict[str, str] = field(default_factory=dict)
    # A verbatim manifest document seeded to disk BYTE-for-byte instead of
    # ``yaml.safe_dump(manifest)`` — the comment-preservation scenario seeds a
    # ruamel-normalized commented manifest this way (``safe_dump`` cannot carry
    # comments). ``None`` uses the dict-dump path.
    raw_manifest: str | None = None
    workers: int = 2
    run_backend: bool = True
    # Worker queue labels: each runs one more ``tai backend worker`` (``backend-queue-<label>``)
    # serving only that label's queue, beside the worker on the settings queue.
    queue_workers: tuple[str, ...] = ()
    # Run the backend variant's liveness process shapes (``BackendVariant.liveness_processes``),
    # each one more ``tai backend`` process named ``backend-<name>``, beside the worker.
    liveness_processes: bool = False
    # Run the backend variant's green-pool workers (``BackendVariant.green_pool_workers``),
    # each one more ``tai backend`` process named ``backend-<pool>``, beside the worker.
    green_pool_workers: bool = False
    run_metrics: bool = True
    auth: bool = False
    # Serve the SUT as a user-owned embed host (uvicorn running the host FastAPI
    # app in ``tai42_e2e_fixtures.embed_main`` that mounts ``create_app()``) instead
    # of the ``tai serve`` fleet. One app process, in-process metrics mode; a
    # backend worker still joins the app-owned worker bus.
    embed: bool = False
    # The ``module:attribute`` ASGI app the embed host serves. The default mounts the tai app
    # at ``/``; a host that mounts it under a path prefix names that prefix in ``path_prefix``.
    embed_app: str = "tai42_e2e_fixtures.embed_main:app"
    # The path the tai app is served under on every app port (``""`` at the root). Every
    # harness request to the app — readiness, the API and MCP clients, the metrics scrape —
    # goes to ``stack.base_url(port)``, the origin plus this prefix.
    path_prefix: str = ""
    # The MCP transport the ``tai serve`` fleet runs (``tai serve --transport``).
    transport: str = "http"
    # How many seconds the app servers keep an idle connection; ``None`` keeps it longer than any test lives.
    keep_alive_seconds: int | None = None
    # Run a respawn-on-exit supervisor that re-launches a serve/backend process the instant
    # it exits — the process manager a deployment runs the app under, which every restart a
    # reload decides relies on (a worker reporting a recycle-class key off its bound value, or
    # that, its state unknown, did not confirm clean when asked once ready): the writer and
    # each sibling it recycles exit gracefully and the supervisor starts them again. It runs
    # from the first spawn; while the fleet boots it brings back only a graceful exit, so a
    # boot failure stays down and is reported. Off by default: a stack without it does not
    # bring an exited process back.
    supervised: bool = False
    # Keep the worker bus URL in the stored ``.env`` instead of the deployment env: no process is
    # started with ``TAI_BUS_REDIS_URL``, and each reaches the bus through the stored copy the
    # harness seeds (``child_env.stored_bus_env``). The bus namespace stays in the deployment env.
    bus_url_stored: bool = False
    # Per-process CWD overrides, keyed by process name (the shared-dir test launches
    # the three kinds from three different working directories).
    cwd_overrides: dict[str, str] = field(default_factory=dict)
    # Env keys that must carry this stack's own loopback app origins
    # (``http://host:port`` for every app port, comma-joined). The origins are
    # only known after boot allocates the ports, so a profile names the keys and
    # the stack fills them in at boot — e.g. the connectors profile pins
    # ``CONNECTORS_REDIRECT_URI_ALLOWLIST`` to the origins the OAuth connect flow
    # signs from ``request.base_url``.
    origin_allowlist_env_keys: list[str] = field(default_factory=list)
    # Origins appended to every loopback ``origin_allowlist_env_keys`` fill: an ``https`` origin
    # a test presents in a request's ``Origin`` header while the stack itself serves plain http.
    extra_allowlist_origins: list[str] = field(default_factory=list)
    # Env keys that must carry the SINGLE replica-B loopback origin
    # (``http://host:port_b``), only known after boot allocates the ports — the
    # channel profile pins ``TAI_PUBLIC_BASE_URL`` at B (so an ask minted on
    # replica A is answered through the callback door on replica B, and telegram's
    # setWebhook URL points at B).
    # Only meaningful on a REPLICAS stack (two app ports).
    replica_b_origin_env_keys: list[str] = field(default_factory=list)
    # The REAL-inbound public-URL fill (empty on every mock leg). A real inbound
    # leg lists here the public-base-URL env keys (e.g. ``TAI_PUBLIC_BASE_URL``)
    # that must carry ``E2E_PUBLIC_BASE_URL`` — the origin the vendor calls back on —
    # instead of the replica-B loopback origin (loopback is unreachable from the
    # vendor). Keys named here OVERRIDE the loopback fill, so a leg opts a key into
    # public mode by adding it here without touching ``replica_b_origin_env_keys``.
    # ``public_base_url`` must be set (from ``E2E_PUBLIC_BASE_URL``) whenever this is
    # non-empty; a real inbound leg refuses to start otherwise.
    public_base_url_env_keys: list[str] = field(default_factory=list)
    public_base_url: str | None = None
    # The REAL-inbound public-origin allowlist fill (empty on every mock leg). Mirrors
    # ``public_base_url_env_keys`` for the ``origin_allowlist_env_keys`` fill site: a real
    # connector leg lists here the allowlist keys (e.g. ``CONNECTORS_REDIRECT_URI_ALLOWLIST``)
    # that must carry the PUBLIC origin (``E2E_PUBLIC_BASE_URL``) — the origin the vendor
    # redirects the OAuth consent back to — instead of this stack's loopback app origins
    # (loopback is unreachable from the vendor). Keys named here OVERRIDE the loopback fill;
    # every key must also appear in ``origin_allowlist_env_keys``. ``public_base_url`` must be
    # set whenever this is non-empty; the leg refuses to start otherwise.
    public_allowlist_env_keys: list[str] = field(default_factory=list)
    # Env keys that must carry THIS stack's own single app origin (``http://host:port``),
    # only known after boot — the single-port (MULTIWORKER) analogue of
    # ``replica_b_origin_env_keys``. The studio profile pins ``TAI_PUBLIC_BASE_URL``
    # here so an ask callback ticket it mints is reachable back on its own origin (the
    # web channel's answer door FORWARDS the answer to that callback URL — a loopback
    # origin resolves, an off-host placeholder does not). Filled from the first app port.
    app_origin_env_keys: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.queue_workers and not self.run_backend:
            raise ValueError(f"stack {self.name!r}: queue_workers {self.queue_workers} need run_backend=True")
        if self.liveness_processes and not self.run_backend:
            raise ValueError(f"stack {self.name!r}: liveness_processes need run_backend=True")
        if self.green_pool_workers and not self.run_backend:
            raise ValueError(f"stack {self.name!r}: green_pool_workers need run_backend=True")


@dataclass
class _ProcSpec:
    """Everything needed to (re)spawn one process — kept so ``restart`` can
    rebuild an identical handle."""

    name: str
    argv: list[str]
    cwd: Path
    env: dict[str, str]
    log_path: Path
