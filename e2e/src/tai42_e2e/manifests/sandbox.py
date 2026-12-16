"""The sandbox stack profiles."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import TYPE_CHECKING

from tai42_e2e.manifests.agent_templates import agent_kind_row
from tai42_e2e.manifests.connectors import plugin_installed_connector
from tai42_e2e.manifests.feature_env import (
    _base_env,
    _llm_env,
    _memory_agent_state_env,
    _redis_agent_state_env,
    _switch,
)
from tai42_e2e.manifests.sessions import build_sessions_stack
from tai42_e2e.manifests.tool_entries import _CORE_ROUTERS, _PROJECTED_API_TOOLS, _builtin_entries, _probe_tools_entry
from tai42_e2e.sandbox_engine import engine_provider_env, sandbox_profile
from tai42_e2e.settings import LLM_PROVIDERS, real_llm_model
from tai42_e2e.signin_fallback import fallback_credential
from tai42_e2e.topology import StackConfig, StackResources, Topology
from tai42_e2e_fixtures.sandbox_proxy import NO_PROXY_SETTING, PROXY_SETTING

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

# The scalar ``sandbox_module`` slots: the process-based fake (every deterministic sandbox
# suite), the REAL local provider (the sandbox-local suites) and the docker provider (the
# ``claude_code`` leg on the published image). A stack names EXACTLY ONE — the sandbox slot is a
# scalar single-instance holder.
_SANDBOX_FAKE_MODULE = "tai42_e2e_fixtures.sandbox_provider"


_SANDBOX_LOCAL_MODULE = "tai42_sandbox_local.provider"


_SANDBOX_DOCKER_MODULE = "tai42_sandbox_docker.provider"


# The ``sandbox_exec`` base tool (a preset target the sandbox doors drive), opted in as a
# ``tools[].module`` row exactly as a deployment does.
_SANDBOX_EXEC_ENTRY = {"title": "builtin-sandbox-exec", "module": "tai42_skeleton.tools.builtin.sandbox_exec"}


# A digest-pinned stub image reference: inert under the fake/local providers (the host is the
# execution environment), but the agent items reject a bare tag, so a digest is required.
_STUB_SESSION_IMAGE = "img@sha256:" + "0" * 64


# The deep agent's entry (its vendor name rides ONLY the agent id): a package whose import
# registers the agent's run tool under its id.
_DEEP_AGENT_ENTRY = {
    "title": "tai-agents-deep",
    "module": "tai42_agents.langchain_deep_agent",
    "include": ["langchain_deep_agent"],
}


#: The ``claude_code`` kind's name, and its sign-in connector's id.
CLAUDE_CODE = "claude_code"


# The ``claude_code`` agent kind: the module its ``agents`` row loads, and the plugin directory its connector ships in.
_CLAUDE_CODE_MODULE = "tai42_agents.claude_code"
_CLAUDE_CODE_PLUGIN = "agents"


# The platform's lookups answering the engine and way hosts of the headless set, so a session's create resolves them.
_CLAUDE_CODE_HOSTS_RESOLVING_MODULE = "tai42_e2e_fixtures.claude_code_hosts_resolving"


# The hosts of the set's own servers (the scripted model server, a case's own server), exempt from the refusing proxy.
_LOOPBACK_HOSTS = "127.0.0.1,localhost"


# The model credential a ``claude_code`` deployment pays for.
_CLAUDE_CODE_CREDENTIAL_SETTING = "TAI_AGENTS_CLAUDE_DEPLOYMENT_CREDENTIAL"


# The gateway's Anthropic-format address: Claude Code adds ``/v1/messages`` itself.
_CLAUDE_GATEWAY_BASE_URL = "https://openrouter.ai/api"


#: The model a template of the gateway's stack runs, in the gateway's naming.
CLAUDE_GATEWAY_MODEL = "anthropic/claude-haiku-4.5"


def build_sandbox_stack(res: StackResources, variants: Variants) -> StackConfig:
    """MULTIWORKER(1), no backend — the deterministic sandbox-kind surface over the fake provider.

    Bare core plus the fake ``sandbox_module`` and, in ``tools``, the ``e2e_sandbox_probe`` pack
    and the ``sandbox_exec`` base tool — the two consumer doors the sandbox-kind / sessions /
    ``sandbox_exec`` / policy suites drive. No agents entry: the sandbox surface is
    backend-invariant, so a single worker serves every probe call."""
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "sandbox_module": _SANDBOX_FAKE_MODULE,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            _SANDBOX_EXEC_ENTRY,
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    return StackConfig(
        name="sandbox",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=_base_env(res, variants),
        workers=1,
        run_backend=False,
        run_metrics=True,
        auth=False,
    )


def _sandbox_local_env(res: StackResources) -> dict[str, str]:
    """The settings of a stack on the ``sandbox-local`` provider: its root on a per-stack dir, and the
    egress ceiling at ``egress``, the open tier, beside the base env's isolation floor ``none``, the
    one isolation the provider gives."""
    return {
        "SANDBOX_LOCAL_ROOT": os.path.join(res.storage_root, "sandbox-local"),
        "TAI_MCP_SANDBOX_EGRESS": "egress",
    }


def build_sandbox_local_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The ``build_sandbox_stack`` shape wiring the REAL local provider instead of the fake.

    A namespace per session on the host over host-directory disks (no docker, no container
    image). The operator policy sits at the provider's isolation ``none`` under the open egress
    ceiling."""
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "sandbox_module": _SANDBOX_LOCAL_MODULE,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            _SANDBOX_EXEC_ENTRY,
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    return StackConfig(
        name="sandbox-local",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env={**_base_env(res, variants), **_sandbox_local_env(res)},
        workers=1,
        run_backend=False,
        run_metrics=True,
        auth=False,
    )


def build_sandbox_local_deep_stack(res: StackResources, variants: Variants) -> StackConfig:
    """``build_sandbox_local_stack`` plus the ``langchain_deep_agent`` entry — the deep agent runs
    end to end under the local provider (its ``SandboxBackend`` reaches the same sandbox
    contract), proving it is provider-agnostic. Deterministic: needs no extra host runtime."""
    manifest = {
        "default_routers": "none",
        "routers_modules": [*_CORE_ROUTERS, "tai42_skeleton.routers.agents"],
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "sandbox_module": _SANDBOX_LOCAL_MODULE,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            _SANDBOX_EXEC_ENTRY,
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = {**_base_env(res, variants), **_sandbox_local_env(res)}
    env.update(_memory_agent_state_env())
    env.update(_llm_env(res))
    env["TAI_AGENTS_LANGCHAIN_DEEP_SESSION_IMAGE"] = _STUB_SESSION_IMAGE
    return StackConfig(
        name="sandbox-local-deep",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=True,
        auth=False,
    )


def _build_claude_code_sessions_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack with the ``claude_code`` kind installed beside the fake kinds: its row, its connector
    and its image. It sets no credential: a turn runs on its owner's connection, a shared one, or the fall-back
    setting a case sets."""
    base = build_sessions_stack(res, variants)
    connector = plugin_installed_connector(_CLAUDE_CODE_PLUGIN)
    manifest = {
        **base.manifest,
        "agents": [*base.manifest["agents"], agent_kind_row(_CLAUDE_CODE_MODULE)],
        "connectors": [*base.manifest["connectors"], connector.model_dump(mode="json", exclude_none=True)],
    }
    return replace(base, manifest=manifest, env={**base.env, "TAI_AGENTS_CLAUDE_BASE_IMAGE": _STUB_SESSION_IMAGE})


def _anthropic_credential_env() -> dict[str, str]:
    """The deployment's credential of a stack whose turns call Anthropic."""
    fields = {"anthropic_api_key": os.environ["ANTHROPIC_API_KEY"]}
    return {_CLAUDE_CODE_CREDENTIAL_SETTING: fallback_credential("api_key", fields)}


def build_sandbox_local_claude_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack with the ``claude_code`` kind over the ``sandbox-local`` provider: a session's engine is
    the real one, run by the ``python3`` of the harness's ``sandbox_local_base_path``. It sets no credential: a
    session runs on its owner's connection. REAL leg: its turns run on the Anthropic key. Access control is on
    (``seed_auth=True``)."""
    base = _build_claude_code_sessions_stack(res, variants)
    switch = _switch()
    env = {**base.env, **_sandbox_local_env(res), "SANDBOX_LOCAL_BASE_PATH": switch.sandbox_local_base_path}
    if switch.is_real("claude_agent"):
        env.update(_anthropic_credential_env())
    return replace(
        base,
        name="sandbox-local-claude",
        manifest={**base.manifest, "sandbox_module": _SANDBOX_LOCAL_MODULE},
        env=env,
    )


def build_claude_agent_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack with the ``claude_code`` kind over the fake provider: a session runs the engine and
    Claude Code as they ship, their model calls reaching the scripted model server (``res.anthropic_base_url``)
    through the deployment's Claude Code settings. Every command of a session runs behind the harness's refusing
    proxy (``res.refusing_proxy_url``), the loopback hosts exempted, so no process reaches a host but the set's own,
    and the platform's lookups answer the kind's engine and way hosts.
    A case's credential is its owner's connection, of any value, its input's files come through the media door, and a
    conversation route's turns bring their thread's lines, both on the redis conversations backend. REAL leg: the model
    calls reach Anthropic on the Anthropic key, with no model server, no proxy and the host's own lookups. Access
    control is on (``seed_auth=True``)."""
    base = _build_claude_code_sessions_stack(res, variants)
    manifest = {
        **base.manifest,
        "routers_modules": [*base.manifest["routers_modules"], "tai42_skeleton.routers.conversations"],
    }
    env = {
        **base.env,
        "CONVERSATIONS_REDIS_URL": res.redis_url,
        "CONVERSATIONS_PREFIX": f"{res.bus_namespace}:conversations",
    }
    if _switch().is_real("claude_agent"):
        return replace(base, name="claude-agent", manifest=manifest, env={**env, **_anthropic_credential_env()})
    if res.anthropic_base_url is None:
        raise RuntimeError("build_claude_agent_stack requires resources.anthropic_base_url, the scripted model server")
    if res.refusing_proxy_url is None:
        raise RuntimeError("build_claude_agent_stack requires resources.refusing_proxy_url, the refusing proxy")
    settings = {"env": {"ANTHROPIC_BASE_URL": res.anthropic_base_url}}
    env.update(
        {
            "TAI_AGENTS_CLAUDE_SETTINGS": json.dumps(settings),
            PROXY_SETTING: res.refusing_proxy_url,
            NO_PROXY_SETTING: _LOOPBACK_HOSTS,
        }
    )
    manifest["lifecycle_modules"] = [*base.manifest["lifecycle_modules"], _CLAUDE_CODE_HOSTS_RESOLVING_MODULE]
    return replace(base, name="claude-agent", manifest=manifest, env=env)


def build_claude_gateway_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack with the ``claude_code`` kind over the fake provider, the real engine reaching its model
    through a gateway: the deployment's settings name the gateway's address and its credential is a bearer token. A
    template names ``CLAUDE_GATEWAY_MODEL``. A real leg's stack alone, it reads the gateway key. Access control is on
    (``seed_auth=True``)."""
    base = _build_claude_code_sessions_stack(res, variants)
    fields = {"anthropic_auth_token": os.environ["OPENROUTER_API_KEY"]}
    env = {
        **base.env,
        _CLAUDE_CODE_CREDENTIAL_SETTING: fallback_credential("auth_token", fields),
        "TAI_AGENTS_CLAUDE_SETTINGS": json.dumps({"env": {"ANTHROPIC_BASE_URL": _CLAUDE_GATEWAY_BASE_URL}}),
    }
    return replace(base, name="claude-gateway", env=env)


def build_claude_docker_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack with the ``claude_code`` kind over the docker provider: a session's engine is the one the
    published image holds (``TAI_E2E_CLAUDE_BASE_IMAGE``), in a container of the compose file's sandbox engine. The
    limits doors are mounted, so a case narrows an owner's network reach. A real leg's stack alone, it reads the
    Anthropic key. Access control is on (``seed_auth=True``)."""
    image = _switch().claude_base_image
    if image is None:
        raise RuntimeError(
            "build_claude_docker_stack requires TAI_E2E_CLAUDE_BASE_IMAGE, the engine's published image as "
            "<name>@sha256:<digest>"
        )
    base = _build_claude_code_sessions_stack(res, variants)
    manifest = {
        **base.manifest,
        "routers_modules": [*base.manifest["routers_modules"], "tai42_skeleton.routers.limits"],
        "sandbox_module": _SANDBOX_DOCKER_MODULE,
    }
    env = {
        **base.env,
        **_anthropic_credential_env(),
        **engine_provider_env(sandbox_profile()),
        "TAI_AGENTS_CLAUDE_BASE_IMAGE": image,
    }
    return replace(base, name="claude-docker", manifest=manifest, env=env)


def build_deep_agent_durable_stack(res: StackResources, variants: Variants) -> StackConfig:
    """REPLICAS + redis checkpoint + fake persistent sandbox — the ``langchain_deep_agent`` durable
    parity home.

    The ``build_agent_async_park_stack`` shape (two deterministically-addressable workers + the
    module-capable checkpoint Redis + the ``TAI_AGENTS_REDIS_*`` park store) PLUS the fake
    ``sandbox_module`` and the ``langchain_deep_agent`` entry. REPLICAS + persistent workspace is
    what lets the durable-parity suite prove a workspace survives across turns AND a cross-worker
    resume re-attaches the SAME volume, with the per-workspace Redis lease serializing two workers.
    REAL leg: the deep agent's one model turn reaches Anthropic server-side through ``get_llm_async``
    keyed off the single ``.env`` ``ANTHROPIC_API_KEY`` (the embeddings group stays on the stub)."""
    if res.checkpoint_redis_url is None:
        raise RuntimeError(
            "build_deep_agent_durable_stack requires resources.checkpoint_redis_url; allocate_resources must run "
            "with allocate_checkpoint_db=True (and TAI_E2E_CHECKPOINT_REDIS_URL must be set)"
        )
    manifest = {
        "default_routers": "none",
        "routers_modules": [*_CORE_ROUTERS, "tai42_skeleton.routers.agents"],
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "sandbox_module": _SANDBOX_FAKE_MODULE,
        "tools": [
            _probe_tools_entry(with_backend_branches=False),
            _SANDBOX_EXEC_ENTRY,
            *_builtin_entries(),
        ],
        "agents": [_DEEP_AGENT_ENTRY],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    env.update(_redis_agent_state_env(res))
    env["TAI_AGENTS_LANGCHAIN_DEEP_SESSION_IMAGE"] = _STUB_SESSION_IMAGE
    # The agents plugin's durable park index rides the plain feature Redis; the async ask refuses
    # loudly without it, and the per-workspace lease serializes the two replicas over it.
    env["TAI_AGENTS_REDIS_URL"] = res.redis_url
    # An async ask park has no blocking waiter, so its expiry leg only resumes when the reaper
    # trips; pin its cadence low so it resumes in seconds rather than on the 30s default.
    env["INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS"] = "1"
    # The scripted-stub model wiring (both groups on the stub) is the default; the REAL leg below
    # repoints ONLY the LLM group at anthropic and leaves the embeddings group on the stub.
    env.update(_llm_env(res))
    # REAL leg: the deep agent's one model turn reaches Anthropic server-side via get_llm_async
    # keyed off the single .env ANTHROPIC_API_KEY (the model cred never enters the session).
    if _switch().is_real("claude_agent"):
        provider = LLM_PROVIDERS["anthropic"]
        env.pop("LLM_BASE_URL", None)
        env["LLM_PROVIDER_LLM"] = provider.provider
        env["LLM_API_KEY"] = os.environ["ANTHROPIC_API_KEY"]
        env["LLM_MODEL"] = real_llm_model(os.environ, provider)
    return StackConfig(
        name="deep-agent-durable",
        topology=Topology.REPLICAS,
        manifest=manifest,
        env=env,
        run_backend=False,
        run_metrics=True,
        auth=False,
    )
