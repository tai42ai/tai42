"""The mounted-MCP stack profiles (postgres, resilience)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from tai42_e2e.manifests.feature_env import _base_env, _pg_env
from tai42_e2e.manifests.tool_entries import (
    _CORE_ROUTERS,
    _EXTENSION_MODULES,
    _PROJECTED_API_TOOLS,
    _builtin_entries,
    _probe_tools_entry,
)
from tai42_e2e.topology import StackConfig, StackResources, Topology

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

# The manifest title the mounted server's tools are prefixed with on this server's MCP
# surface (``postgres_<verb>_<schema>_<table>``).
POSTGRES_MCP_TITLE = "postgres"


# The probe relation the ``postgres_mcp_stack`` fixture seeds into the stack's service
# database BEFORE boot, so the child introspects it into a full CRUD tool set and the round
# trip reads the seeded row back through the mounted select tool. It is the one relation of
# that database, so the child's schema is the probe's alone. ``schema`` + ``table`` flatten
# (``.`` → ``_``) into each generated tool name.
POSTGRES_MCP_PROBE_SCHEMA = "public"


POSTGRES_MCP_PROBE_TABLE = "widgets"


POSTGRES_MCP_PROBE_ROW_NAME = "b8-seed-widget"


def postgres_mcp_tool_name(verb: str) -> str:
    """The name a generated per-table CRUD tool for the probe relation binds under on THIS
    server's MCP surface: the package names each tool ``<verb>_<schema>_<table>`` and the
    mount prefixes it with the manifest title (``normalized_name`` lowercases and prefixes,
    yielding ``postgres_<verb>_<schema>_<table>``)."""
    return f"{POSTGRES_MCP_TITLE}_{verb}_{POSTGRES_MCP_PROBE_SCHEMA}_{POSTGRES_MCP_PROBE_TABLE}"


def build_postgres_mcp_stack(res: StackResources, variants: Variants) -> StackConfig:
    """MULTIWORKER(1), no backend/metrics, auth off — the shipped
    ``tai42-mcp-dynamic-postgres`` mounted as a product-level external MCP.

    The manifest's single ``mcp`` entry launches the ``tai42-mcp-dynamic-postgres`` console script
    over stdio by its bare name: the launch resolves it in the interpreter environment's scripts
    directory, where the venv's install put it. The child is a DYNAMIC/codegen MCP: at startup it
    introspects the connected schema and generates per-table CRUD tools
    (``<verb>_<schema>_<table>``), which the app's boot-time MCP loader binds onto this server's
    MCP surface under the ``postgres`` title prefix — so a test lists them over the server's own
    ``/mcp`` and drives one query round trip through the product. The ``postgres_mcp_stack``
    fixture seeds a known probe table into the stack's service database BEFORE boot so those
    tools exist to be discovered.

    The connection targets the stack's service database (``res.service_pg_db``), an empty
    database of its own on the harness Postgres, never the clone the feature stores use: the
    child introspects every relation of the database it connects to. It is passed via the
    package's ``PG_*`` settings env (``env_prefix`` ``PG_``), never ``args`` (credentials in
    argv would show in the child's process listing). ``TOOLS_DIR`` points the child's generated
    tool modules at a per-stack directory under the stack root, off the package's shared
    ``~/.cache`` default so concurrent stacks never race one codegen dir."""
    if res.service_pg_db is None:
        raise RuntimeError(
            "build_postgres_mcp_stack requires resources.service_pg_db; allocate_resources must run "
            "with allocate_service_pg_db=True"
        )
    # PG_HOST/PG_PORT/PG_DB/PG_USER/PG_PASSWORD — the exact five keys the package's
    # PostgresSettings reads (bare ``PG_`` prefix); ``_pg_env("")`` renders them verbatim.
    child_env = _pg_env("", res, dbname=res.service_pg_db)
    child_env["TOOLS_DIR"] = str(Path(res.storage_root).with_name("postgres_mcp_tools"))
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": _EXTENSION_MODULES,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            *_builtin_entries(),
        ],
        # The first-of-its-kind manifest-``mcp`` mount: exactly one transport (``command``),
        # launcher-only ``env`` alongside it (no ``args`` — the child's stdio + overwrite
        # defaults already generate every CRUD tool). Connection rides the child env, not argv.
        "mcp": [
            {
                "title": POSTGRES_MCP_TITLE,
                "config": {
                    "type": "stdio",
                    "command": "tai42-mcp-dynamic-postgres",
                    "env": child_env,
                },
            }
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    return StackConfig(
        name="postgres-mcp",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=_base_env(res, variants),
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=False,
    )


# The manifest title the managed server's tools are prefixed with on this server's MCP
# surface (``resilience_<tool>``); also the ``{title}`` the reload / status ops key on.
RESILIENCE_MCP_TITLE = "resilience"


def resilience_mcp_tool_name(name: str) -> str:
    """The name a managed-server tool binds under on THIS server's MCP surface: the mount
    prefixes each tool with the manifest title (``resilience_<tool>``)."""
    return f"{RESILIENCE_MCP_TITLE}_{name}"


def build_resilience_mcp_stack(res: StackResources, variants: Variants, *, mcp_url: str) -> StackConfig:
    """MULTIWORKER(1), no backend/metrics, auth off — the managed MCP server mounted over
    streamable-http as a product-level external MCP for the connection-resilience scenario.

    The single ``mcp`` entry points at ``mcp_url`` (the http endpoint of the test-owned
    ``managed_mcp_server`` subprocess), so the app's boot-time MCP loader discovers its tools
    (``ping`` / ``echo`` / ``reflect_env``) and binds them under the ``resilience`` title
    prefix. One worker keeps the passive dispatch health the scenario reads from
    ``GET /api/mcp-status`` in the same process that serves the tool calls."""
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": _EXTENSION_MODULES,
        "storage_module": variants.storage.module,
        "tools": [*_builtin_entries()],
        # Exactly one transport (``url``): a plain non-managed http MCP entry, so no
        # connector auth glue is injected — ``ping`` needs none. fastmcp infers the
        # streamable-http transport from the ``/mcp`` path.
        "mcp": [
            {
                "title": RESILIENCE_MCP_TITLE,
                "config": {"type": "http", "url": mcp_url},
            }
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    return StackConfig(
        name="mcp-resilience",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=_base_env(res, variants),
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=False,
    )


# The manifest title the misbehaving server's tools are prefixed with on this server's MCP
# surface (``misbehaving_<tool>``).
MISBEHAVING_MCP_TITLE = "misbehaving"

# A per-call dispatch timeout small enough that the ``hang`` tool's sleep trips it within a
# test's patience (and below the MCP client's own read patience), overriding the 300s default.
MISBEHAVING_MCP_CALL_TIMEOUT_SECONDS = "2"


def misbehaving_mcp_tool_name(name: str) -> str:
    """The name a misbehaving-server tool binds under on THIS server's MCP surface: the mount
    prefixes each tool with the manifest title (``misbehaving_<tool>``)."""
    return f"{MISBEHAVING_MCP_TITLE}_{name}"


def build_misbehaving_mcp_stack(res: StackResources, variants: Variants) -> StackConfig:
    """MULTIWORKER(1), no backend/metrics, auth off — the low-level ``misbehaving_mcp_server``
    mounted over stdio as a product-level external MCP for the dispatch-failure scenario.

    The single ``mcp`` entry launches the fixture with the SUT's own interpreter over stdio, so
    the app's boot-time MCP loader discovers its tools (``ok`` / ``bad_schema`` / ``hang`` /
    ``plain_text``) and binds them under the ``misbehaving`` title prefix. The server misbehaves
    in the exact shapes a downstream MCP inflicts on the dispatch seam (an output-schema
    mismatch, a call that never returns, a non-JSON text body), so a test drives each through the
    product's own run-tool door. One worker keeps the passive dispatch health in the process that
    serves the calls. ``TAI_MCP_CALL_TIMEOUT_SECONDS`` is lowered so the ``hang`` call times out
    within the test's patience."""
    env = _base_env(res, variants)
    env["TAI_MCP_CALL_TIMEOUT_SECONDS"] = MISBEHAVING_MCP_CALL_TIMEOUT_SECONDS
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": _EXTENSION_MODULES,
        "storage_module": variants.storage.module,
        "tools": [*_builtin_entries()],
        # Exactly one transport (``command``): a plain non-managed stdio MCP entry launched with
        # the SUT interpreter, so no connector auth glue is injected. The child needs no PATH —
        # the absolute interpreter path resolves the ``-m`` launch regardless of the launch env.
        "mcp": [
            {
                "title": MISBEHAVING_MCP_TITLE,
                "config": {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": ["-m", "tai42_e2e_fixtures.misbehaving_mcp_server"],
                },
            }
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    return StackConfig(
        name="mcp-misbehaving",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=False,
    )


# The manifest title the replicas pair mounts the managed server under; its tools bind as
# ``acme_<tool>`` on both replicas' MCP surfaces.
REPLICAS_MCP_TITLE = "acme"


def replicas_mcp_tool_name(name: str) -> str:
    """The name a managed-server tool binds under on the replicas pair (``acme_<tool>``)."""
    return f"{REPLICAS_MCP_TITLE}_{name}"


def build_replicas_mcp_stack(res: StackResources, variants: Variants, *, mcp_url: str) -> StackConfig:
    """REPLICAS (two ``--workers 1`` masters over one Postgres and one bus), no backend or
    metrics, auth off — the managed MCP server mounted over streamable-http on both replicas.

    The single ``mcp`` entry points at ``mcp_url`` (the test-owned ``ManagedHttpMcpServer``),
    so each replica binds its tools (``ping`` / ``echo`` / ``reflect_env``) under the ``acme``
    title prefix. The probe tools entry carries ``e2e_echo``, the base a stored preset is
    built over. A config write on one replica is broadcast to the other over the bus, so a
    test reads the same selection and presets from both ports."""
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": _EXTENSION_MODULES,
        "storage_module": variants.storage.module,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            *_builtin_entries(),
        ],
        "mcp": [
            {
                "title": REPLICAS_MCP_TITLE,
                "config": {"type": "http", "url": mcp_url},
            }
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    return StackConfig(
        name="replicas-mcp",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=_base_env(res, variants),
        run_backend=False,
        run_metrics=False,
        auth=False,
    )
