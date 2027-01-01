"""Harness self-tests — keep the harness honest: a stack boots and tears down
leak-free, and no profile's env ever carries ``PROMETHEUS_MULTIPROC_DIR`` (the
metrics-dir hard rule)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e import Infra, StackConfig, StackResources, ports
from tai42_e2e.manifests import (
    build_agents_stack,
    build_auth_stack,
    build_bare_stack,
    build_bridge_publishing_stack,
    build_channel_stack,
    build_connections_stack,
    build_core_stack,
    build_discovered_connectors_stack,
    build_doors_stack,
    build_embed_stack,
    build_extensions_stack,
    build_memory_stack,
    build_minimal_stack,
    build_monitoring_stack,
    build_plugin_doors_users_stack,
    build_replicas_stack,
    build_schedule_stack,
    build_stripe_stack,
    build_studio_stack,
)
from tai42_e2e.settings import HarnessSettings
from tai42_e2e.stack import TaiStack
from tai42_e2e.variants import Variants, resolve_variants

from ._resources_support import UNSERVED_BROKER_URL, UNSERVED_URL, never_booted_resources

# The profiles the multiproc-env sweep below renders on its one sentinel, each asserted
# free of ``PROMETHEUS_MULTIPROC_DIR``.
_SWEPT_BUILDERS: list[Callable[[StackResources, Variants], StackConfig]] = [
    build_minimal_stack,
    build_bare_stack,
    build_core_stack,
    build_embed_stack,
    build_replicas_stack,
    build_schedule_stack,
    build_auth_stack,
    build_agents_stack,
    build_studio_stack,
    build_connections_stack,
    build_discovered_connectors_stack,
    build_extensions_stack,
    build_memory_stack,
    build_monitoring_stack,
    build_channel_stack,
    build_stripe_stack,
    build_doors_stack,
    build_plugin_doors_users_stack,
    build_bridge_publishing_stack,
]


@pytest.mark.backendless
@pytest.mark.needs("process")
async def test_stack_boots_and_tears_down_leak_free(fresh_stack: Callable[..., TaiStack]) -> None:
    # The minimal stack this boots runs no backend worker, so it exercises no
    # backend seam and buys nothing on the non-default legs.
    stack = fresh_stack(build_minimal_stack)
    assert all(handle.is_running() for handle in stack.procs.values())
    allocated = list(stack.app_ports) + ([stack.metrics_port] if stack.metrics_port else [])
    stack.teardown()
    # After teardown every port is free and no child survives.
    for port in allocated:
        assert ports.is_free(port), f"port {port} still bound after teardown"
    assert not any(handle.is_running() for handle in stack.procs.values())


@pytest.mark.backendless
@pytest.mark.needs("process")
async def test_a_multi_worker_serve_gets_the_worker_healthcheck_window(
    fresh_stack: Callable[..., TaiStack], infra: Infra
) -> None:
    # A spawned uvicorn worker answers its master's health ping only once it has imported
    # the serve stack; the harness hands ``tai serve`` its configured window for that.
    stack = fresh_stack(build_core_stack)
    assert stack.config.workers > 1
    argv = stack.specs["serve"].argv
    flag = argv.index("--timeout-worker-healthcheck")
    assert argv[flag + 1] == str(infra.settings.worker_healthcheck_timeout)
    assert all(handle.is_running() for handle in stack.procs.values())


@pytest.mark.needs("no-stack")
def test_harness_never_sets_multiproc_env() -> None:
    # A sentinel carrying every coordinate a listed profile needs — including the ones
    # only some backends or profiles read (a broker URL for celery, the Studio dist) —
    # so the sweep renders every listed profile on every backend leg rather than
    # erroring on one.
    sentinel = never_booted_resources(
        llm_base_url=f"{UNSERVED_URL}/v1",
        gh_webhook_secret="x",
        connectors_kek="k",
        connectors_state_hmac_key="h",
        idp_base_url=UNSERVED_URL,
        langfuse_host="http://127.0.0.1:3000",
        langfuse_public_key="pk",
        langfuse_secret_key="sk",
        otel_traces_endpoint=f"{UNSERVED_URL}/v1/traces",
        broker_url=UNSERVED_BROKER_URL,
        studio_dist_path="/tmp/e2e-studio-dist",
        telegram_api_base_url=UNSERVED_URL,
        slack_api_base_url=f"{UNSERVED_URL}/api",
        twilio_api_base_url=UNSERVED_URL,
        whatsapp_api_base_url=UNSERVED_URL,
        oauth_mcp_base_url=UNSERVED_URL,
    )
    variants = resolve_variants(HarnessSettings())
    for builder in _SWEPT_BUILDERS:
        config = builder(sentinel, variants)
        assert "PROMETHEUS_MULTIPROC_DIR" not in config.env, f"{config.name} env leaks PROMETHEUS_MULTIPROC_DIR"
