"""The boot runtime: infra coordinates, the serve manifest + child env, and booting one consumer to health."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from _consumer_boot_gate.boot_failure import BootFailure, parse_boot_failure
from _consumer_boot_gate.consumers import Consumer, member_dist_name
from _consumer_boot_gate.process import MIGRATE_TIMEOUT_S, VENV_PY_TIMEOUT_S, run_gate_step
from _consumer_boot_gate.provides import Provides, read_provides
from _consumer_boot_gate.versioning import _fail

_HEALTH_DEADLINE_S = 90.0


@dataclass(frozen=True)
class IdentityFixture:
    """The gate's own identity provider: a plugin member dir of the candidate tree.

    Installed editable beside the core so access control is on for every boot. ``dir`` is the member dir
    relative to the tree root, ``dist_name`` its distribution, ``providers`` the identity providers it
    registers (the head of the auth-provider chain) and ``lifecycle`` the modules mounted so they register.
    """

    dir: str
    dist_name: str
    providers: tuple[str, ...]
    lifecycle: tuple[str, ...]


def read_identity_fixture(repo_root: Path, identity_dir: str) -> IdentityFixture:
    """Read the identity fixture from its member dir's ``pyproject.toml`` and ``tai-plugin.yml``.

    A dir without either file, or whose descriptor provides no identity provider, fails loudly.
    """
    import yaml

    member = repo_root / identity_dir
    pyproject = member / "pyproject.toml"
    descriptor = member / "tai-plugin.yml"
    if not pyproject.is_file():
        _fail(f"identity dir {identity_dir}: no pyproject.toml at {pyproject}, so it ships no distribution to install")
    if not descriptor.is_file():
        _fail(f"identity dir {identity_dir}: no tai-plugin.yml at {descriptor}, so it declares no provider to mount")
    provides = read_provides(yaml.safe_load(descriptor.read_text()) or {})
    if not provides.providers:
        _fail(f"identity dir {identity_dir}: its tai-plugin.yml provides no identity provider (kind 'identity')")
    return IdentityFixture(
        dir=identity_dir,
        dist_name=member_dist_name(pyproject),
        providers=tuple(provides.providers),
        lifecycle=tuple(provides.lifecycle),
    )


def _db_binding_env(provides: Provides) -> dict[str, str]:
    """Pin a store-backed consumer's migration component to the default database.

    So ``tai db migrate`` applies its chain and its boot-time schema gate passes (an unbound
    component is skipped by the migrator and then fails the gate at boot).
    """
    if not provides.db_component:
        return {}
    slug = re.sub(r"[^A-Z0-9]", "_", provides.db_component.upper())
    return {f"TAI_DB_BINDING_{slug}": "default"}


def auth_providers(provides: Provides, identity: IdentityFixture) -> list[str]:
    """The access-control auth-provider chain for a boot.

    The gate's own identity provider plus every provider the consumer registers (so the
    accounts-provider boot check passes for an accounts/identity plugin), each named once.
    """
    return list(dict.fromkeys([*identity.providers, *provides.providers]))


# The platform routers a served app always mounts, plus the access-control doors
# (api_keys/login) the on posture needs. Kept minimal and generic: the health and
# metrics probes, the tool/config surface, and the auth doors.
_CORE_ROUTERS = (
    "tai42_skeleton.routers.health",
    "tai42_skeleton.routers.metrics",
    "tai42_skeleton.routers.tools",
    "tai42_skeleton.routers.config",
    "tai42_skeleton.routers.api_keys",
    "tai42_skeleton.routers.login",
)

# Every builtin tool module the skeleton ships, so a consumer composing a core tool finds it served.
_CORE_TOOLS = (
    "tai42_skeleton.tools.builtin.connections",
    "tai42_skeleton.tools.builtin.doors",
    "tai42_skeleton.tools.builtin.file_loader",
    "tai42_skeleton.tools.builtin.get_pairing_code",
    "tai42_skeleton.tools.builtin.interactions",
    "tai42_skeleton.tools.builtin.sandbox_exec",
    "tai42_skeleton.tools.builtin.sessions",
    "tai42_skeleton.tools.builtin.states",
)


def _tools_row(module: str, connector: str | None) -> dict[str, str]:
    row = {"title": module, "module": module}
    if connector is not None:
        row["connector"] = connector
    return row


def build_manifest(provides: Provides, identity: IdentityFixture) -> dict:
    """The serve manifest for one consumer: the core surface plus the consumer's declared surface.

    The core surface is the core routers, every skeleton builtin tool module, and the operation
    projection at its platform default (``api_tools`` left unset).

    The additive modules (routers, tools, channels, extensions, lifecycle) AND the exclusive
    slots it selects (``backend_module`` / ``storage_module`` / ``sandbox_module`` /
    ``monitoring_module`` / ``agents``), so the plugin's module is imported and registers. The
    identity fixture's lifecycle modules are always present so access control resolves a
    provider; a module is mounted once.
    """
    lifecycle = list(dict.fromkeys([*identity.lifecycle, *provides.lifecycle]))
    routers = [*_CORE_ROUTERS, *provides.routers]
    manifest: dict = {
        "default_routers": "none",
        "lifecycle_modules": lifecycle,
        "routers_modules": routers,
        "tools": [
            _tools_row(module, connector)
            for module, connector in {**dict.fromkeys(_CORE_TOOLS), **provides.tools}.items()
        ],
    }
    if provides.channels:
        manifest["channel_modules"] = [module for _name, module in provides.channels]
    if provides.extensions:
        manifest["extensions_modules"] = provides.extensions
    if provides.backend_module:
        manifest["backend_module"] = provides.backend_module
    if provides.storage_module:
        manifest["storage_module"] = provides.storage_module
    if provides.sandbox_module:
        manifest["sandbox_module"] = provides.sandbox_module
    if provides.monitoring_module:
        manifest["monitoring_module"] = provides.monitoring_module
    if provides.agents:
        manifest["agents"] = [{"title": module, "module": module} for module in provides.agents]
    return manifest


# The minimal placeholder config a consumer whose provider is BUILT EAGERLY at
# registration (a monitoring backend's ``register`` calls its factory, which reads
# its credentials at boot) needs to import and register. The values satisfy the
# provider's settings validation without reaching a live service — its client
# connects lazily on first use, never at boot — so health-ready proves the module
# imported and its registration ran. Keyed by distribution name; a provider that
# reads its settings lazily (storage/backend register a class whose config is read
# at call time) needs no entry.
_BOOT_PLACEHOLDER_ENV: dict[str, dict[str, str]] = {
    "tai42-monitoring-langfuse": {
        "LANGFUSE_HOST": "http://127.0.0.1:1",
        "LANGFUSE_PUBLIC_KEY": "pk-boot-gate",
        "LANGFUSE_SECRET_KEY": "sk-boot-gate",
        "OTEL_PYTHON_SDK_INTERNAL_METRICS_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:1/v1/traces",
    },
}


def _slot_env(provides: Provides, dist_name: str, infra: Infra) -> dict[str, str]:
    """The env an exclusive-slot consumer's boot needs beyond the base.

    A registered task backend refuses to boot without the worker bus (the backend-runtime and
    server processes must converge on config reloads), so its queue Redis — the CI job's — is
    pinned. It also refuses an in-memory hooks registry (the backend process matches the events
    it raises against its own registry); the base env already sets ``HOOKS_REDIS_URL`` for every
    consumer, so nothing more is added here. A provider built eagerly at registration gets its
    documented placeholder config.
    """
    env: dict[str, str] = {}
    if provides.backend_module:
        env["TAI_BUS_REDIS_URL"] = infra.redis_url
    env.update(_BOOT_PLACEHOLDER_ENV.get(dist_name, {}))
    return env


def _host_storage_env(dist_name: str, boot_dir: Path) -> dict[str, str]:
    """The directory a provider that keeps its state on the host's disk is given, inside ``boot_dir``.

    Its default is a system directory the deployment makes writable for the server's user; the
    gate's user cannot make one.
    """
    if dist_name == "tai42-sandbox-local":
        return {"SANDBOX_LOCAL_ROOT": str(boot_dir / "sandbox-local")}
    return {}


def _channel_env(provides: Provides, redis_url: str) -> dict[str, str]:
    """Each mounted channel binds its own Redis (``CHANNEL_<NAME>_REDIS_URL``).

    A channel refuses to register its inbound doors without one, so a channel consumer could
    never reach the route-registration surface the gate exercises.
    """
    return {f"CHANNEL_{name.upper()}_REDIS_URL": redis_url for name, _module in provides.channels if name}


def _external_service_env(dist_name: str, blackhole_url: str) -> dict[str, str]:
    """The deployment config a network-declaring consumer needs to boot far enough to reach its service.

    Every OUTBOUND endpoint is pointed at ``blackhole_url`` (a closed loopback port the gate
    allocates), or at a unix socket path nothing serves where a network endpoint would need a
    client identity the gate has none of.

    A deployment supplies these credentials; the gate has no live messaging API, identity
    provider or container engine to point them at, so the endpoint is a black hole by design. The
    boot then exercises install -> import -> registration -> lifecycle up to the external
    boundary and surfaces a connection-class error there — the signal that the plugin's
    startup needs an external service
    the gate cannot stand in for, distinct from a candidate-core break. This provisions
    config the same way :data:`_BOOT_PLACEHOLDER_ENV` and :func:`_slot_env` do; the
    install-only-vs-broken classification never keys on the distribution name, only on the
    declared network permission and the runtime error class.
    """
    import secrets

    if dist_name == "tai42-channel-telegram":
        return {
            "CHANNEL_TELEGRAM_BOT_TOKEN": "9900000000:consumer-boot-gate",
            "CHANNEL_TELEGRAM_WEBHOOK_SECRET": secrets.token_hex(16),
            "TAI_PUBLIC_BASE_URL": blackhole_url,
            "CHANNEL_TELEGRAM_DEFAULT_RECIPIENT": "1",
            "CHANNEL_TELEGRAM_API_BASE_URL": blackhole_url,
        }
    if dist_name == "tai42-sandbox-docker":
        return {
            "SANDBOX_DOCKER_HOST": "unix:///nonexistent/docker.sock",
            "SANDBOX_DOCKER_NETFILTER_IMAGE": "docker:28-dind-rootless",
        }
    if dist_name == "tai42-channel-slack":
        return {
            "CHANNEL_SLACK_BOT_USER_ID": "U0BOOTGATE",
            "CHANNEL_SLACK_BOT_TOKEN": "xoxb-consumer-boot-gate",
            "CHANNEL_SLACK_SIGNING_SECRET": secrets.token_hex(16),
            "CHANNEL_SLACK_API_BASE_URL": blackhole_url,
        }
    return {}


@dataclass
class Infra:
    redis_url: str
    pg_host: str
    pg_port: str
    pg_user: str
    pg_password: str


def _infra_from_args(args: argparse.Namespace) -> Infra:
    return Infra(
        redis_url=args.redis_url,
        pg_host=args.pg_host,
        pg_port=str(args.pg_port),
        pg_user=args.pg_user,
        pg_password=args.pg_password,
    )


def _boot_env(
    config_dir: Path, manifest_path: Path, venv_bin: Path, db_name: str, infra: Infra, providers: list[str]
) -> dict[str, str]:
    """The child environment a served app boots under.

    The file config source, one Postgres database serving every component (each component
    binds to ``default``), the shared Redis, and access control on with the ``providers``
    chain selected.
    """
    return {
        "PATH": os.pathsep.join([str(venv_bin), "/usr/local/bin", "/usr/bin", "/bin"]),
        "HOME": os.environ.get("HOME", str(config_dir)),
        "TAI_CONFIG_MODE": "file",
        "TAI_CONFIG_DIR_PATH": str(config_dir),
        "TAI_MANIFEST_PATH": str(manifest_path),
        "TAI_DATABASE_DEFAULT_PG_HOST": infra.pg_host,
        "TAI_DATABASE_DEFAULT_PG_PORT": infra.pg_port,
        "TAI_DATABASE_DEFAULT_PG_USER": infra.pg_user,
        "TAI_DATABASE_DEFAULT_PG_PASSWORD": infra.pg_password,
        "TAI_DATABASE_DEFAULT_PG_DB": db_name,
        "TAI_DEFAULT_REDIS_URL": infra.redis_url,
        "ACCESS_CONTROL_ENABLE": "true",
        "ACCESS_CONTROL_AUTH_PROVIDERS": json.dumps(providers),
        "ACCESS_CONTROL_REDIS_URL": infra.redis_url,
        "INTERACTIONS_REDIS_URL": infra.redis_url,
        "TAI_TOOL_RUNS_REDIS_URL": infra.redis_url,
        "HOOKS_REDIS_URL": infra.redis_url,
        "SUB_MCP_REDIS_URL": infra.redis_url,
        "CONNECTOR_STORE_REDIS_URL": infra.redis_url,
        "TAI_RATE_LIMIT_REDIS_URL": infra.redis_url,
    }


def _run_venv_py(venv_bin: Path, code: str, payload: dict, *, what: str) -> subprocess.CompletedProcess[str]:
    """Run a short Python snippet in the boot venv (which carries the Postgres and Redis clients).

    Passes ``payload`` as a JSON argv. The gate's own runtime env therefore needs neither
    client — the infra writes ride the same interpreter the app boots under. ``what`` names the
    step so a stalled infra call fails the gate loudly within a bound.
    """
    return run_gate_step(
        [str(venv_bin / "python"), "-c", code, json.dumps(payload)],
        what=what,
        timeout=VENV_PY_TIMEOUT_S,
        capture_output=True,
        text=True,
    )


def _create_database(venv_bin: Path, infra: Infra) -> str:
    """A fresh, empty database for one boot.

    So the migration chain and the access-control seed always start clean and boots never
    collide.
    """
    code = (
        "import json,sys,secrets,psycopg\n"
        "p=json.loads(sys.argv[1])\n"
        "name='consumer_boot_'+secrets.token_hex(6)\n"
        "with psycopg.connect(host=p['h'],port=p['port'],user=p['u'],password=p['pw'],"
        "dbname='postgres',autocommit=True) as c:\n"
        "    c.execute('CREATE DATABASE \"'+name+'\"')\n"
        "sys.stdout.write(name)\n"
    )
    result = _run_venv_py(venv_bin, code, _pg_payload(infra), what="creating a fresh boot database")
    if result.returncode != 0 or not result.stdout.strip():
        _fail(f"could not create a fresh boot database: {result.stderr.strip()[-400:]}")
    return result.stdout.strip()


def _seed_access_control(venv_bin: Path, db_name: str, infra: Infra) -> None:
    """Seed the minimum access-control state a health probe needs to answer 200.

    A root key in the identity provider's store and a policy row, plus a route table pinning
    the readiness probes public and mapping every other path to a scope the root satisfies.
    Without it, access control answers /health 403 and readiness could never confirm a
    healthy boot.
    """
    code = (
        "import json,sys,secrets,hashlib,psycopg,redis\n"
        "p=json.loads(sys.argv[1])\n"
        "hashed=hashlib.sha256(('sk-'+secrets.token_urlsafe(24)).encode()).hexdigest()\n"
        "rc=redis.Redis.from_url(p['redis'],decode_responses=True)\n"
        "try:\n"
        "    rc.hset('ac:key:'+hashed,mapping={'user_id':'root','description':'boot-gate','owner_user_id':'root'})\n"
        "    rc.set('ac:management:key:root',hashed)\n"
        "finally:\n"
        "    rc.close()\n"
        "with psycopg.connect(host=p['h'],port=p['port'],user=p['u'],password=p['pw'],dbname=p['db']) as conn:\n"
        "    with conn.cursor() as cur:\n"
        "        cur.execute('INSERT INTO access_control_policies (user_id, scopes) VALUES (%s, %s) "
        "ON CONFLICT (user_id) DO UPDATE SET scopes = EXCLUDED.scopes',('root',['*']))\n"
        "        cur.executemany('INSERT INTO access_control_routes (url, scope_id, pattern) VALUES (%s, %s, %s) "
        "ON CONFLICT (url) DO UPDATE SET scope_id = EXCLUDED.scope_id, pattern = EXCLUDED.pattern',"
        "[('/health','public',None),('/metrics','public',None),"
        "('/all-routes','all',r'^/(?!health$)(?!metrics$).*$')])\n"
        "    conn.commit()\n"
    )
    payload = {**_pg_payload(infra), "db": db_name, "redis": infra.redis_url}
    result = _run_venv_py(venv_bin, code, payload, what="seeding access control for the boot")
    if result.returncode != 0:
        _fail(f"could not seed access control for the boot: {result.stderr.strip()[-400:]}")


def _pg_payload(infra: Infra) -> dict:
    return {"h": infra.pg_host, "port": infra.pg_port, "u": infra.pg_user, "pw": infra.pg_password}


def _allocate_port() -> int:
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def boot_consumer(
    consumer: Consumer, venv_bin: Path, provides: Provides, identity: IdentityFixture, workdir: Path, infra: Infra
) -> BootFailure | None:
    """Boot one consumer against the candidate core and wait for health.

    Returns ``None`` on a healthy boot, or the parsed :class:`BootFailure` when the serve
    process exits before health or never becomes ready.
    """
    import signal
    import time
    import urllib.error
    import urllib.request

    import yaml

    tai = venv_bin / "tai"
    config_dir = workdir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = config_dir / "manifest.yml"
    manifest_path.write_text(yaml.safe_dump(build_manifest(provides, identity), sort_keys=False))

    db_name = _create_database(venv_bin, infra)
    blackhole_url = f"http://127.0.0.1:{_allocate_port()}"
    env = {
        **_boot_env(config_dir, manifest_path, venv_bin, db_name, infra, auth_providers(provides, identity)),
        **_channel_env(provides, infra.redis_url),
        **_db_binding_env(provides),
        **_slot_env(provides, consumer.dist_name, infra),
        **_host_storage_env(consumer.dist_name, workdir),
        **(_external_service_env(consumer.dist_name, blackhole_url) if provides.network else {}),
    }

    migrate = run_gate_step(
        [str(tai), "db", "migrate"],
        what=f"{consumer.label}: tai db migrate",
        timeout=MIGRATE_TIMEOUT_S,
        env=env,
        capture_output=True,
        text=True,
    )
    if migrate.returncode != 0:
        return BootFailure(handlers=(), routes=(), detail=f"tai db migrate failed: {migrate.stderr.strip()[-500:]}")
    _seed_access_control(venv_bin, db_name, infra)

    port = _allocate_port()
    log_path = workdir / "serve.log"
    with log_path.open("w") as log_file:
        proc = subprocess.Popen(  # noqa: S603 fixed, trusted argv; no shell and no user input
            [
                str(tai),
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--workers",
                "1",
                "--manifest-path",
                str(manifest_path),
            ],
            env=env,
            cwd=str(config_dir),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    health_url = f"http://127.0.0.1:{port}/health"
    ready = False
    deadline = time.monotonic() + _HEALTH_DEADLINE_S
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(health_url, timeout=3) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                time.sleep(1.0)
    finally:
        if proc.poll() is None:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    if ready:
        return None
    return parse_boot_failure(log_path.read_text())
