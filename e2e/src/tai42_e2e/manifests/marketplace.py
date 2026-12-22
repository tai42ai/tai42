"""The marketplace stack profiles."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from tai42_e2e.manifests.feature_env import _base_env, _switch
from tai42_e2e.manifests.sessions import build_sessions_stack
from tai42_e2e.manifests.tool_entries import _CORE_ROUTERS, _PROJECTED_API_TOOLS, _builtin_entries, _probe_tools_entry
from tai42_e2e.topology import StackConfig, StackResources, Topology

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants


def stack_plugins_dir(res: StackResources) -> str:
    """The stack's plugins directory (``TAI_PLUGINS_DIR``): a sibling of ``storage/``
    under the stack root, so the plugin environments outlive a serve-process restart
    and are torn down only with the stack."""
    return str(Path(res.storage_root).parent / "plugins")


def marketplace_client_env(res: StackResources) -> dict[str, str]:
    """The settings that wire a stack's marketplace client at the harness-run registry and package index.

    The registry, a short advisories poll, and the plugins directory a packaged install builds the plugin
    environments in. The installer runs pip inheriting the worker env, so ``PIP_INDEX_URL`` reaches every plugin
    environment build; the PEP 503 root is /simple/. REAL marketplace-pypi drops the fixture index so pip resolves
    the tai42 packages from real pypi.org (the registry-side ingest repoint — MP_PYPI_BASE_URL / MP_GITHUB_API_BASE —
    lives in the harness-run marketplace runner, ``marketplace.py``)."""
    if res.marketplace_url is None or res.package_index_url is None:
        raise RuntimeError(
            "a marketplace stack requires resources.marketplace_url and resources.package_index_url; "
            "its fixture allocates the registry + package index and passes them as resource_kwargs"
        )
    env = {
        "MARKETPLACE_URL": res.marketplace_url,
        "MARKETPLACE_ADVISORIES_POLL": "true",
        "MARKETPLACE_ADVISORIES_INTERVAL_S": "1",
        "TAI_PLUGINS_DIR": stack_plugins_dir(res),
    }
    if not _switch().is_real("marketplace-pypi"):
        env["PIP_INDEX_URL"] = f"{res.package_index_url}/simple/"
    return env


def build_marketplace_stack(res: StackResources, variants: Variants) -> StackConfig:
    """MULTIWORKER(1) with the marketplace client wired at the harness-run
    registry: the marketplace router, a short advisories poll, and the package
    index the installer resolves wheels from, and the plugins directory a packaged
    install builds the plugin environments in.

    One worker so an install's manifest patch + reload is observed on a deterministic
    process (a fleet could serve the post-reload tool listing off a not-yet-reloaded
    worker). No backend, no metrics sidecar — nothing marketplace-shaped touches
    either."""
    manifest = {
        "default_routers": "none",
        "routers_modules": [*_CORE_ROUTERS, "tai42_skeleton.routers.marketplace"],
        # The probe entry attaches a proxy branch, so the proxy extension must load
        # alongside prometheus or extension validation aborts boot.
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "storage_module": variants.storage.module,
        "tools": [_probe_tools_entry(with_backend_branches=False), *_builtin_entries()],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    # The attribution store binds to the ``default`` database (skeleton component)
    # _base_env already declares — the stack's own per-run clone.
    env = {**_base_env(res, variants), **marketplace_client_env(res)}
    return StackConfig(
        name="marketplace",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=False,
    )


def build_marketplace_supervised_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The marketplace stack, SUPERVISED, with one backend runtime on the bus.

    ``supervised=True`` runs the harness respawn-on-exit supervisor, so an env change of a
    recycle-class key an install loaded rolls a real recycle (the backend sibling recycled,
    the serve writer's own exit respawned). The recycle step budget is widened so a respawned worker's boot fits the
    per-step census wait, as on the recycle stack, and the fleet apply window covers the
    retire's drain floor at that budget (3 x 90 s) plus the reload's own 60 s, as there. A leaving
    worker announces its runtime's stop phase plus the app's shutdown bounds (2 x 20 s + 20 s +
    90 s = 170 s at this env), and the step stays the replacement's boot-and-rejoin window, as
    there. The serve workers' 10 s graceful-shutdown cap stays at its default, as there: a roll
    outlasts it, but the writer restarts only after its reply and no leg stops a serve worker
    while its request rolls."""

    base = build_marketplace_stack(res, variants)
    manifest = {**base.manifest, "backend_module": variants.backend.module}
    env = {**base.env, "TAI_TOOL_RUNS_SHUTDOWN_DRAIN_SECONDS": "90", "TAI_BUS_APPLY_TIMEOUT": "330"}
    return replace(base, name="marketplace-supervised", manifest=manifest, env=env, run_backend=True, supervised=True)


def build_marketplace_quarantine_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The marketplace stack with the zeta compat fixture's tool module
    already wired into the manifest — the home of the boot-abort spec.

    The manifest carries the installer-shaped config row
    (``{"title": <module>, "module": <module>}``) for zeta's tool module, exactly
    what an install's manifest patch persists. The spec's fixture completes the
    picture BEFORE boot: it lays the zeta wheel into the current plugin layer build and
    seeds its attribution row, forging the state a core upgrade strands an
    installed plugin in — present on disk, wired in the manifest, attributed in
    the store, its declared contract range excluding the running contract — then runs
    ``tai marketplace rebuild``, which leaves zeta out of the layer."""
    from tai42_e2e.fixture_catalog import ZETA_TOOLS_MODULE

    base = build_marketplace_stack(res, variants)
    manifest = {
        **base.manifest,
        "tools": [*base.manifest["tools"], {"title": ZETA_TOOLS_MODULE, "module": ZETA_TOOLS_MODULE}],
    }
    return replace(base, name="marketplace-quarantine", manifest=manifest)


def build_marketplace_authz_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The marketplace stack with access control ON — the home of the declared-public
    route tier / per-method pin.

    Same marketplace wiring as ``build_marketplace_stack`` (registry client, package
    index, install door) with the identity provider + Postgres policy store wired ON,
    so an installed plugin's declared-PUBLIC route answers unauthenticated while its
    sibling AUTHED route/method still rejects an anonymous caller. Booted with
    ``seed_auth=True`` (the fixture passes it to ``boot_stack``) so the install door is
    reachable with the seeded root key and the readiness probes stay public."""
    base = build_marketplace_stack(res, variants)
    manifest = {**base.manifest, "lifecycle_modules": [variants.identity.lifecycle_module]}
    env = {**base.env, "ACCESS_CONTROL_ENABLE": "true", **variants.identity.auth_provider_env()}
    return replace(base, name="marketplace-authz", manifest=manifest, env=env, auth=True)


def build_marketplace_connectors_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The marketplace stack with the connections surface mounted — the home of the
    descriptor-only (``source='spec'``) install lifecycle of an item shipping a connector.

    Same single-worker marketplace wiring as ``build_marketplace_stack`` (registry
    client, package index, install door) PLUS the connections router over a live connector
    store (bound to the ``default`` database, random per-stack crypto keys) so an installed
    item's connector is listed at ``GET /api/connections/connectors`` and a ``form`` connect
    launches its managed stdio MCP server. The stack's OAuth/MCP stub base
    (``res.idp_base_url``) is the value the seeded iota item's sign-in is rendered against,
    so the installed manifest's connector matches this stack's IdP.
    One worker so an install's manifest patch + reload is observed on a deterministic
    process."""
    manifest = {
        "default_routers": "none",
        "routers_modules": [
            *_CORE_ROUTERS,
            "tai42_skeleton.routers.marketplace",
            "tai42_skeleton.routers.connections",
        ],
        # The probe entry attaches a proxy branch, so the proxy extension must load
        # alongside prometheus or extension validation aborts boot.
        "extensions_modules": ["tai42_toolbox.extensions.prometheus", "tai42_toolbox.extensions.proxy"],
        "storage_module": variants.storage.module,
        "tools": [_probe_tools_entry(with_backend_branches=False), *_builtin_entries()],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = {**_base_env(res, variants), **marketplace_client_env(res)}
    # The connector store binds to the ``default`` database (skeleton component) _base_env
    # already declares, so it is live; its Redis cache rides the shared feature Redis.
    if res.connectors_kek is not None:
        env["CONNECTORS_KEK"] = res.connectors_kek
    if res.connectors_state_hmac_key is not None:
        env["CONNECTORS_STATE_HMAC_KEY"] = res.connectors_state_hmac_key
    return StackConfig(
        name="marketplace-connectors",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=False,
        # The connect flow signs the deployment origin and validates the request-derived
        # redirect_uri against this allowlist fail-closed; the app port is known only at
        # boot, so the stack fills it with its own origin.
        origin_allowlist_env_keys=["CONNECTORS_REDIRECT_URI_ALLOWLIST"],
    )


def build_marketplace_no_store_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The marketplace stack with NO storage provider: a deployment that keeps no stored files.

    Identical to :func:`build_marketplace_stack` but with the ``storage_module`` dropped from the manifest, so only
    the missing provider decides an install that needs stored files."""
    base = build_marketplace_stack(res, variants)
    manifest = {key: value for key, value in base.manifest.items() if key != "storage_module"}
    return replace(base, name="marketplace-nostore", manifest=manifest)


def build_marketplace_skills_stack(res: StackResources, variants: Variants) -> StackConfig:
    """The sessions stack with its marketplace client wired at the harness-run registry and package index.

    An installed skill's files are stored files a template names and a session of the fake kind is built with, so
    the install door, the stored files, the agents family and the sessions over the fake sandbox provider serve one
    deployment. Seeded with a root key (``seed_auth=True``): the install door is the root key's."""
    base = build_sessions_stack(res, variants)
    return replace(base, name="marketplace-skills", env={**base.env, **marketplace_client_env(res)})
