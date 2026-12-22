"""The tool-extension stack profile."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_e2e.manifests.feature_env import PUBLIC_BASE_URL, _base_env
from tai42_e2e.manifests.tool_entries import _CORE_ROUTERS, _PROJECTED_API_TOOLS, PROBE_TOOLS_TITLE, _builtin_entries
from tai42_e2e.topology import StackConfig, StackResources, Topology

if TYPE_CHECKING:
    from tai42_e2e.variants import Variants

# Extension modules the extensions profile loads so its probe-tool branches resolve —
# startup extension-validation aborts loudly on a referenced-but-unloaded extension.
_TOOL_EXTENSION_MODULES = [
    "tai42_toolbox.extensions.batch",
    "tai42_toolbox.extensions.cache",
    "tai42_toolbox.extensions.chain",
    "tai42_toolbox.extensions.output_schema",
    "tai42_skeleton.extensions.builtin.monitor",
    "tai42_skeleton.extensions.builtin.ask_external",
]


# The JSON Schema the ``output_schema`` extension is author-bound to. ``e2e_worker_info``'s
# result satisfies it; ``e2e_echo``'s (a bare string) cannot — the validate-and-raise half.
_OUTPUT_SCHEMA_CONFIG = {
    "name": "output_schema",
    "config": {
        "schema": {
            "type": "object",
            "properties": {"pid": {"type": "integer"}},
            "required": ["pid"],
        }
    },
}

# What ``e2e_bytes`` answers on the wire: its bytes in base64, checked as the caller reads them.
_BASE64_OUTPUT_CONFIG = {
    "name": "output_schema",
    "config": {
        "schema": {
            "type": "object",
            "properties": {"raw": {"type": "string", "pattern": "^/w==$"}},
            "required": ["raw"],
        }
    },
}


def build_extensions_stack(res: StackResources, variants: Variants) -> StackConfig:
    """MULTIWORKER(1), no backend — the home of the tool-extension coverage specs
    (cache / chain / output_schema / monitor / ask_external).

    Single worker on purpose: the ``cache`` wrapper's value store is process-local, so a
    two-worker fleet could serve a repeat call from another worker's empty store and mask
    the cache. The fixture monitoring backend records each opened span onto the probe
    channel, so a ``monitor`` branch call shows its ``run`` span and none of the extension's;
    the interactions router + public base URL drive the ``ask_external`` flow. The probe
    tools carry one branch per extension under test."""
    manifest = {
        "default_routers": "none",
        "routers_modules": _CORE_ROUTERS,
        "extensions_modules": _TOOL_EXTENSION_MODULES,
        "monitoring_module": "tai42_e2e_fixtures.monitor_backend",
        "storage_module": variants.storage.module,
        "tools": [
            {
                "title": PROBE_TOOLS_TITLE,
                "module": "tai42_e2e_fixtures.tools",
                "extensions": {
                    # cache: a repeat identical call is served from the store, so
                    # the wrapped tool's record side effect fires only once.
                    "e2e_record": [["cache"]],
                    # cache over a tool whose hints are typing names: the branch runs
                    # by name (the in-process run_tool door), not only over MCP.
                    "e2e_typed_echo": [["cache"]],
                    # cache over a tool that yields: a repeat call answers the same items.
                    "e2e_yielding": [["cache"]],
                    # chain: transform e2e_echo's output with jq into e2e_record's args;
                    # monitor: suppressed under the call's run span; output_schema:
                    # echo's string result violates the bound schema (validate-and-raise half).
                    "e2e_echo": [["chain"], ["monitor"], [_OUTPUT_SCHEMA_CONFIG], ["batch"]],
                    # output_schema: worker_info's dict result satisfies the bound
                    # schema, so its branch is the advertise-and-pass half.
                    "e2e_worker_info": [[_OUTPUT_SCHEMA_CONFIG]],
                    # output_schema over bytes: the schema is checked on the answer's own form.
                    "e2e_bytes": [[_BASE64_OUTPUT_CONFIG]],
                    # ask_external: drive the human-in-the-loop external ask off the
                    # link the wrapped tool builds from the callback url.
                    "e2e_external_link": [["ask_external"]],
                },
            },
            *_builtin_entries(),
        ],
        "api_tools": _PROJECTED_API_TOOLS,
        "user_tools": ["ask", "reload_config"],
    }
    env = _base_env(res, variants)
    # ask_external opens an external-format ask, which mints a callback ticket from the
    # deployment's public address.
    env["TAI_PUBLIC_BASE_URL"] = PUBLIC_BASE_URL
    # The budget of one jq job in its compute worker (the chain's transform included): a
    # program past it has its worker killed and the call fails. Every jq program the
    # extension specs run ends in milliseconds; the runaway-program spec waits this long.
    env["JQ_TIMEOUT_SECONDS"] = "2"
    # One compute worker in the serve process: the call that follows a runaway program runs
    # on the worker pebble started in place of the killed one, so it proves the replacement.
    env["COMPUTE_WORKERS"] = "1"
    return StackConfig(
        name="extensions",
        topology=Topology.MULTIWORKER,
        manifest=manifest,
        env=env,
        workers=1,
        run_backend=False,
        run_metrics=False,
        auth=False,
    )
