"""The sessions' stacks: the sessions family mounted beside the fake kinds, over the fake sandbox provider.

The clock stack runs every session on a short lifetime and a fast walk, its default sandbox profile set to a short
idle time once it is up, so a sleep, an expiry and a retried close are reached within a case; the take-over stack lets
a holder's lease lapse within one, bounds a worker's stop of its holders within seconds, and runs no backend process, so
a serve replica holds each of its sessions; the session-routes stack adds the conversation routes and the recording
channels, with their split caps, to the same short lease, a lost worker's thread lease lapsing within a case; the
retention stack removes an ended session within seconds of its end.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.agent_templates import agent_kind_row, build_agent_templates_stack
from tai42_e2e.manifests.connectors import (
    _connector_rows,
    channel_installed_connector,
    connector_keys_env,
    fake_item_connector,
)
from tai42_e2e.manifests.feature_env import STUB_CHANNEL_MODULE
from tai42_e2e.manifests.tool_entries import _CONNECTIONS_TOOLS_ENTRY, _SESSIONS_TOOLS_ENTRY
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL, RECORDING_PLAIN_CHANNEL
from tai42_e2e_kinds.names import DECLARING_KINDS_MODULE, LINE_CHANNEL, LINE_CHANNEL_MODULE, TRANSIENT_KIND_MODULE

if TYPE_CHECKING:
    from tai42_e2e.topology import StackConfig, StackResources
    from tai42_e2e.variants import Variants

#: The process-based fake provider every session of the e2e sets runs on: no real provider opens one.
SANDBOX_FAKE_MODULE = "tai42_e2e_fixtures.sandbox_provider"

#: The managed MCP server the sessions stack mounts as an outside entry, launched with the SUT's interpreter.
MANAGED_MCP_SERVER_MODULE = "tai42_e2e_fixtures.managed_mcp_server"

#: The fixture route that writes a session's input under a door the registry does not hold.
UNDECLARED_DOOR_INPUT_MODULE = "tai42_e2e_fixtures.undeclared_door_input"

#: The fixture route that tells whether the worker answering it holds a session.
SESSION_HOLDER_MODULE = "tai42_e2e_fixtures.session_holder"

#: The channels that record what they are handed, each with a door a test posts a participant's message to.
RECORDING_CHANNEL_MODULE = "tai42_e2e_fixtures.recording_channel"

#: The split cap of each recording channel: they declare none, reaching no medium, and a channel with no cap refuses
#: every send.
RECORDING_MAX_MESSAGE_CHARS = {RECORDING_CHANNEL: 8000, RECORDING_PLAIN_CHANNEL: 8000}

#: The fake connect-ask step, registered on the connections facade at the module's import.
CONNECT_ASK_STEP_MODULE = "tai42_e2e_fixtures.connect_ask_step"

#: The platform's lookups answering the sign-in kind's way-host names, so a session's create resolves them.
SIGNIN_WAY_HOSTS_RESOLVING_MODULE = "tai42_e2e_fixtures.signin_way_hosts_resolving"

#: The title of the outside MCP server the sessions stack mounts: its tools are named ``<title>_<tool>``.
SESSIONS_MOUNTED_MCP_TITLE = "mounted"

#: The deployment ceiling the session sets run under: a template that asks for no tier opens on it.
SESSIONS_NETWORK_CEILING = "egress"

#: The bound of a ``background.finished`` result on the sessions stacks: a work's result past it goes to a file.
SESSIONS_EVENT_RESULT_MAX_BYTES = 4096

#: The largest file transfer into a session on the sessions stacks, so a put past it is refused within a case.
SESSIONS_PUT_FILE_MAX_BYTES = 1024 * 1024

#: The media door's bound of a document on the sessions stacks, so an upload past it is refused within a case.
SESSIONS_MEDIA_DOCUMENT_MAX_BYTES = 64 * 1024

#: The clock stack's times: a session sleeps after ``SESSIONS_CLOCK_IDLE_SECONDS`` idle, the default sandbox
#: profile's, and expires ``SESSIONS_CLOCK_LIFETIME_SECONDS`` after its open.
SESSIONS_CLOCK_IDLE_SECONDS = 3
SESSIONS_CLOCK_LIFETIME_SECONDS = 25

#: How long the retention stack keeps an ended session before its removal.
SESSIONS_SHORT_RETENTION_SECONDS = 5

#: How often the retention stack's media reaper reclaims the media made due.
SESSIONS_MEDIA_REAPER_INTERVAL_SECONDS = 1

#: The lease a holder keeps and the walk's interval on the short-lease stacks.
SESSIONS_SHORT_LEASE_SECONDS = 3
SESSIONS_FAST_WALK_SECONDS = 1

#: How long a worker's stop on the short-lease stacks waits for its holders before it ends their tasks.
SESSIONS_SHORT_STOP_SECONDS = 3.0

#: The session-routes stack's thread lease and its refresh: a thread whose delivering worker is lost is taken by its
#: next message within a case.
SESSION_ROUTES_THREAD_LEASE_SECONDS = 10
SESSION_ROUTES_THREAD_LEASE_REFRESH_SECONDS = 3

#: The longest a run's read of its input's turn waits on the sessions stack, in seconds.
SESSIONS_INPUT_WAIT_MAX_SECONDS = 5

#: How often the sessions stack's interactions reaper passes: a session's ask is ended by its expiry only at a pass.
SESSIONS_EXPIRY_REAPER_INTERVAL_SECONDS = 1

#: How long a request on the sessions stacks waits for a published app's start to listen, so a start that never does
#: is answered within a case.
SESSIONS_APP_START_TIMEOUT_SECONDS = 10


def build_sessions_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The template family's stack with the sessions family mounted over the fake sandbox provider.

    It loads the declaring kinds, and the transient kind where the deployment's setting turns it on. Beside the
    sessions and media routers it mounts the fixture route entering the input seam under an undeclared door, the one
    telling whether its worker holds a session, and the managed MCP server over stdio as the outside entry
    ``SESSIONS_MOUNTED_MCP_TITLE``.
    Access control is on, so a session is its opener's; the network ceiling is ``egress``, a work's result is
    bounded at ``SESSIONS_EVENT_RESULT_MAX_BYTES``, a file transfer at ``SESSIONS_PUT_FILE_MAX_BYTES`` and a
    document through the media door at ``SESSIONS_MEDIA_DOCUMENT_MAX_BYTES``, and a run's read of its input's turn
    at ``SESSIONS_INPUT_WAIT_MAX_SECONDS``; the interactions reaper passes every
    ``SESSIONS_EXPIRY_REAPER_INTERVAL_SECONDS``, so an ask expires within seconds of its deadline; the redis
    conversations backend holds the media door's metadata; the
    projected ``session_input`` is branched into
    ``session_input_schedule_task`` so a schedule's fire writes an input, and the builtin ``session_wait`` and
    ``connection_request`` load. The connections
    and connectors routers serve a kind's connections over the stack's connector keys, an ``oauth`` way's sign-in
    through the stack's stub sign-in service where it has one; the fake connect-ask step is registered, and the
    platform's lookups answer the sign-in kind's way-host names. The conversations store, the media door's metadata
    among it, is on the stack's Redis. The publications router serves publications under the public address's host, a
    published app's start waited for ``SESSIONS_APP_START_TIMEOUT_SECONDS``, beside the limits, ownership and
    system-kinds routers."""
    base = build_agent_templates_stack(res, variants)
    manifest = {
        **base.manifest,
        "lifecycle_modules": [
            *base.manifest.get("lifecycle_modules", []),
            CONNECT_ASK_STEP_MODULE,
            SIGNIN_WAY_HOSTS_RESOLVING_MODULE,
        ],
        "routers_modules": [
            *base.manifest["routers_modules"],
            "tai42_skeleton.routers.sessions",
            "tai42_skeleton.routers.media",
            "tai42_skeleton.routers.connections",
            "tai42_skeleton.routers.connectors",
            "tai42_skeleton.routers.publications",
            "tai42_skeleton.routers.limits",
            "tai42_skeleton.routers.ownership",
            "tai42_skeleton.routers.system_kinds",
            UNDECLARED_DOOR_INPUT_MODULE,
            SESSION_HOLDER_MODULE,
        ],
        "agents": [
            *base.manifest["agents"],
            agent_kind_row(DECLARING_KINDS_MODULE),
            agent_kind_row(TRANSIENT_KIND_MODULE),
        ],
        "sandbox_module": SANDBOX_FAKE_MODULE,
        "tools": [*base.manifest["tools"], _SESSIONS_TOOLS_ENTRY, _CONNECTIONS_TOOLS_ENTRY],
        "api_tools": {**base.manifest.get("api_tools", {}), "extensions": {"session_input": [["schedule_task"]]}},
        "mcp": [
            *base.manifest.get("mcp", []),
            {
                "title": SESSIONS_MOUNTED_MCP_TITLE,
                "config": {"type": "stdio", "command": sys.executable, "args": ["-m", MANAGED_MCP_SERVER_MODULE]},
            },
        ],
    }
    env = {
        **base.env,
        "TAI_MCP_SANDBOX_EGRESS": SESSIONS_NETWORK_CEILING,
        "TAI_SESSIONS_EVENT_RESULT_MAX_BYTES": str(SESSIONS_EVENT_RESULT_MAX_BYTES),
        "TAI_SANDBOX_PUT_FILE_MAX_BYTES": str(SESSIONS_PUT_FILE_MAX_BYTES),
        "MEDIA_INGEST_MAX_DOCUMENT_BYTES": str(SESSIONS_MEDIA_DOCUMENT_MAX_BYTES),
        "TAI_SESSIONS_INPUT_WAIT_MAX_SECONDS": str(SESSIONS_INPUT_WAIT_MAX_SECONDS),
        "INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS": str(SESSIONS_EXPIRY_REAPER_INTERVAL_SECONDS),
        "TAI_PUBLICATIONS_START_TIMEOUT_SECONDS": str(SESSIONS_APP_START_TIMEOUT_SECONDS),
        "CONVERSATIONS_REDIS_URL": res.redis_url,
        "CONVERSATIONS_PREFIX": f"{res.bus_namespace}:conversations",
    }
    env.update(connector_keys_env(res))
    # The OAuth connect flow validates the deployment origin against this allowlist fail-closed; the
    # ports are known only at boot, so the stack fills it with its replicas' origins.
    return replace(
        base,
        name="sessions",
        manifest=manifest,
        env=env,
        origin_allowlist_env_keys=[*base.origin_allowlist_env_keys, "CONNECTORS_REDIRECT_URI_ALLOWLIST"],
    )


def _build_short_lease_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack whose holders' leases lapse and whose walk takes them over within seconds, a worker's stop
    waiting ``SESSIONS_SHORT_STOP_SECONDS`` for its holders."""
    base = build_sessions_stack(res, variants)
    env = {
        **base.env,
        "TAI_SESSIONS_LEASE_SECONDS": str(SESSIONS_SHORT_LEASE_SECONDS),
        "TAI_SESSIONS_REAP_INTERVAL_SECONDS": str(SESSIONS_FAST_WALK_SECONDS),
        "TAI_SESSIONS_STOP_SECONDS": str(SESSIONS_SHORT_STOP_SECONDS),
    }
    return replace(base, env=env)


def build_sessions_takeover_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The short-lease stack with no backend process: a serve replica holds each session, so a case finds the holder,
    loses, stalls or stops it, and the replica beside it takes the session over."""
    return replace(_build_short_lease_stack(res, variants), name="sessions-takeover", run_backend=False)


def build_session_routes_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The short-lease stack with the conversation routes mounted over its conversations store, the recording channels
    loaded with their split caps, the fake channel item's ``many`` connector installed, and the line channel loaded with
    its own: a route-opened session's home, its holder lost within a case, and the thread lease of a delivering worker
    lost with it lapsing within one."""
    base = _build_short_lease_stack(res, variants)
    manifest = {
        **base.manifest,
        "channel_modules": [
            *base.manifest.get("channel_modules", []),
            RECORDING_CHANNEL_MODULE,
            LINE_CHANNEL_MODULE,
        ],
        "routers_modules": [*base.manifest["routers_modules"], "tai42_skeleton.routers.conversations"],
        "connectors": [
            *base.manifest.get("connectors", []),
            *_connector_rows([channel_installed_connector(), fake_item_connector(LINE_CHANNEL)]),
        ],
    }
    # The asks' answers post to the interactions callback door, whose per-IP limiter buckets all
    # loopback traffic together: its windows are pinned high so test volume never trips it (the
    # limiter stays on).
    env = {
        **base.env,
        "CONVERSATIONS_MAX_MESSAGE_CHARS": json.dumps(RECORDING_MAX_MESSAGE_CHARS),
        "CONVERSATIONS_THREAD_LEASE_SECONDS": str(SESSION_ROUTES_THREAD_LEASE_SECONDS),
        "CONVERSATIONS_THREAD_LEASE_REFRESH_SECONDS": str(SESSION_ROUTES_THREAD_LEASE_REFRESH_SECONDS),
        "TAI_RATE_LIMIT_FAMILIES__INTERACTIONS_CALLBACK__LIMIT": "100000",
        "TAI_RATE_LIMIT_FAMILIES__INTERACTIONS_CALLBACK__BURST": "100000",
    }
    return replace(base, name="session-routes", manifest=manifest, env=env)


def build_sessions_clock_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The short-lease stack whose sessions expire within seconds."""
    base = _build_short_lease_stack(res, variants)
    env = {**base.env, "TAI_SESSIONS_MAX_LIFETIME_SECONDS": str(SESSIONS_CLOCK_LIFETIME_SECONDS)}
    return replace(base, name="sessions-clock", env=env)


def build_sessions_retention_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The clock stack whose ended sessions are removed ``SESSIONS_SHORT_RETENTION_SECONDS`` after their end.

    Its media reaper passes every ``SESSIONS_MEDIA_REAPER_INTERVAL_SECONDS``, so a removed session's media is read
    gone on the served-media route within seconds."""
    base = build_sessions_clock_stack(res, variants)
    env = {
        **base.env,
        "TAI_SESSIONS_RETENTION_SECONDS": str(SESSIONS_SHORT_RETENTION_SECONDS),
        "MEDIA_INGEST_REAPER_INTERVAL_SECONDS": str(SESSIONS_MEDIA_REAPER_INTERVAL_SECONDS),
    }
    return replace(base, name="sessions-retention", env=env)


#: The operation face the curated-faces stack's ``api_tools.exclude`` names.
SESSIONS_EXCLUDED_FACE = "delete_agent"


def build_sessions_curated_faces_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack whose ``api_tools.exclude`` names the face ``SESSIONS_EXCLUDED_FACE``: no tool there."""
    base = build_sessions_stack(res, variants)
    api_tools = base.manifest["api_tools"]
    manifest = {
        **base.manifest,
        "api_tools": {**api_tools, "exclude": [*api_tools.get("exclude", []), SESSIONS_EXCLUDED_FACE]},
    }
    return replace(base, name="sessions-curated-faces", manifest=manifest)


def build_sessions_without_public_address_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack with no deployment public address: the machinery refuses an ``external`` ask. The stub
    channel, whose startup needs that address, is not loaded."""
    base = build_sessions_stack(res, variants)
    manifest = {
        **base.manifest,
        "channel_modules": [module for module in base.manifest["channel_modules"] if module != STUB_CHANNEL_MODULE],
    }
    env = {key: value for key, value in base.env.items() if key != "TAI_PUBLIC_BASE_URL"}
    return replace(base, name="sessions-without-public-address", manifest=manifest, env=env)


__all__ = [
    "MANAGED_MCP_SERVER_MODULE",
    "RECORDING_CHANNEL_MODULE",
    "RECORDING_MAX_MESSAGE_CHARS",
    "SANDBOX_FAKE_MODULE",
    "SESSIONS_APP_START_TIMEOUT_SECONDS",
    "SESSIONS_CLOCK_IDLE_SECONDS",
    "SESSIONS_CLOCK_LIFETIME_SECONDS",
    "SESSIONS_EVENT_RESULT_MAX_BYTES",
    "SESSIONS_EXCLUDED_FACE",
    "SESSIONS_EXPIRY_REAPER_INTERVAL_SECONDS",
    "SESSIONS_FAST_WALK_SECONDS",
    "SESSIONS_INPUT_WAIT_MAX_SECONDS",
    "SESSIONS_MEDIA_DOCUMENT_MAX_BYTES",
    "SESSIONS_MEDIA_REAPER_INTERVAL_SECONDS",
    "SESSIONS_MOUNTED_MCP_TITLE",
    "SESSIONS_NETWORK_CEILING",
    "SESSIONS_PUT_FILE_MAX_BYTES",
    "SESSIONS_SHORT_LEASE_SECONDS",
    "SESSIONS_SHORT_RETENTION_SECONDS",
    "SESSIONS_SHORT_STOP_SECONDS",
    "SESSION_HOLDER_MODULE",
    "SESSION_ROUTES_THREAD_LEASE_REFRESH_SECONDS",
    "SESSION_ROUTES_THREAD_LEASE_SECONDS",
    "UNDECLARED_DOOR_INPUT_MODULE",
    "build_session_routes_stack",
    "build_sessions_clock_stack",
    "build_sessions_curated_faces_stack",
    "build_sessions_retention_stack",
    "build_sessions_stack",
    "build_sessions_takeover_stack",
    "build_sessions_without_public_address_stack",
]
