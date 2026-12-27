"""What a create or a prepare refuses before anything is written: the policy, the provider's facets and the reach."""

from __future__ import annotations

import uuid

from tai42_contract.sandbox import (
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxIsolation,
    SandboxPolicy,
    SandboxRefusedError,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    isolation_strength,
    network_openness,
)

from tai42_kit.sandbox.markers import MARKER_SANDBOX
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy, resolve_way_hosts

_NETWORK_UNAVAILABLE = "the network is not available"
_NO_ALLOW_LIST = "this provider cannot enforce an egress allow-list"


def resolve_spec(spec: SandboxSessionSpec, policy: SandboxPolicy) -> SandboxSessionSpec:
    """Return ``spec`` resolved against ``policy``, or refuse it with :class:`SandboxSpecRejectedError`.

    The effective isolation is baked in and a fresh key given to an ephemeral spec that names none;
    the labels are the consumer's as given.
    """
    if network_openness(spec.network) > network_openness(policy.egress):
        raise SandboxSpecRejectedError(
            f"policy refused: network {spec.network!r} is looser than the egress ceiling {policy.egress!r}"
        )
    if spec.isolation is None:
        effective_isolation = policy.isolation
    else:
        if isolation_strength(spec.isolation) < isolation_strength(policy.isolation):
            raise SandboxSpecRejectedError(
                f"policy refused: isolation {spec.isolation!r} is below the floor {policy.isolation!r}"
            )
        effective_isolation = spec.isolation
    if spec.durability == "persistent" and not policy.durable:
        raise SandboxSpecRejectedError(
            "policy refused: a persistent session was requested while durable workspaces are disabled"
        )
    reserved = sorted(key for key in spec.labels if key.startswith(MARKER_SANDBOX))
    if reserved:
        raise SandboxSpecRejectedError(
            f"policy refused: label keys {reserved} are in the reserved {MARKER_SANDBOX!r} namespace, "
            "which is kit-owned for the recovery and must not be supplied by a consumer"
        )
    workspace_key = spec.workspace_key if spec.workspace_key is not None else f"eph-{uuid.uuid4().hex}"
    return spec.model_copy(update={"workspace_key": workspace_key, "isolation": effective_isolation})


def check_offered(
    spec: SandboxSessionSpec, capabilities: ProviderCapabilities, *, egress_allow_list: bool, internal_cidrs: bool
) -> None:
    """Refuse a policy-resolved ``spec`` that needs a facet ``capabilities`` does not offer.

    ``egress_allow_list`` is whether the public reach in force is a list's; ``internal_cidrs`` whether
    the deployment states its own private network.
    """
    if spec.network not in capabilities.tiers:
        raise SandboxSpecRejectedError(f"this provider does not enforce the network tier {spec.network}")
    if spec.network == "egress" and egress_allow_list and not capabilities.egress_allow_list:
        raise SandboxSpecRejectedError(_NO_ALLOW_LIST)
    if spec.network == "internal" and capabilities.internal_cidrs and not internal_cidrs:
        raise SandboxSpecRejectedError(
            "the internal tier needs TAI_SANDBOX_INTERNAL_CIDRS: the deployment's private network is not stated"
        )
    check_isolation_offered(spec.isolation, capabilities)
    caps = [name for name in ("cpu", "memory_mb") if getattr(spec, name) is not None]
    if caps and not capabilities.caps:
        raise SandboxSpecRejectedError(f"this provider does not enforce the resource caps {', '.join(caps)}")
    if spec.env and not capabilities.create_env:
        raise SandboxSpecRejectedError("this provider does not carry a session's env")
    if spec.disk_class is not None and not capabilities.disk_classes:
        raise SandboxSpecRejectedError("this provider runs one disk class; a disk class is not a facet it can honour")
    if spec.prepared_environment is not None and capabilities.environment is None:
        raise SandboxSpecRejectedError("provider cannot honor prepared_environment: it prepares no environment")


def check_isolation_offered(isolation: SandboxIsolation | None, capabilities: ProviderCapabilities) -> None:
    """Refuse an ``isolation`` the provider does not reach: a session's effective one, or a preparation's floor."""
    if isolation not in capabilities.isolation:
        raise SandboxSpecRejectedError(f"this provider does not reach the isolation {isolation}")


def check_reach(spec: SandboxSessionSpec, reach: ReachPolicy) -> None:
    """Refuse a ``spec`` that needs an entry of ``reach`` that did not build, or an engine host ``reach`` holds not.

    A spec needs each of its engine hosts and, on the ``egress`` tier, every entry of the allow-list.
    """
    engine_hosts = {entry.name: entry for entry in reach.engine_hosts}
    for host in spec.engine_hosts:
        entry = engine_hosts.get(host)
        if entry is None:
            raise SandboxRefusedError(f"{_NETWORK_UNAVAILABLE}: engine hosts: {host} is not in the reach in force")
        _refuse_unbuilt(entry)
    if spec.network == "egress":
        for entry in reach.allow_list:
            _refuse_unbuilt(entry)


def check_environment_offered(definition: PreparedEnvironment, offered: SandboxEnvironmentCapability) -> None:
    """Refuse a definition that asks the provider's environment form for what it does not honour."""
    if definition.packages.apt and not offered.apt:
        raise SandboxSpecRejectedError(
            f"this provider materialises a cached {offered.form} and cannot install apt packages; "
            "the base image carries them"
        )
    if definition.image is not None and not offered.custom_image:
        raise SandboxSpecRejectedError(
            "this provider runs the platform's images; a custom image is not a facet it can honour"
        )


def check_prepare_offered(
    definition: PreparedEnvironment, capabilities: ProviderCapabilities, *, egress_allow_list: bool
) -> None:
    """Refuse the prepare of a definition that fetches packages under a list ``capabilities`` cannot enforce.

    ``egress_allow_list`` is whether the public reach in force is a list's.
    """
    if egress_allow_list and not capabilities.egress_allow_list and _fetches_packages(definition):
        raise SandboxSpecRejectedError(_NO_ALLOW_LIST)


def check_prepare_reach(definition: PreparedEnvironment, reach: ReachPolicy) -> None:
    """Refuse the prepare of a definition that fetches packages while an entry of the allow-list did not build."""
    if _fetches_packages(definition):
        for entry in reach.allow_list:
            _refuse_unbuilt(entry)


def _fetches_packages(definition: PreparedEnvironment) -> bool:
    """Whether the prepare fetches packages, on the ``egress`` tier: it needs the list as an ``egress`` create does."""
    packages = definition.packages
    return bool(packages.apt or packages.pip or packages.npm)


async def resolve_way_host_addresses(spec: SandboxSessionSpec) -> tuple[str, ...]:
    """Every address of ``spec``'s way hosts, or the refusal naming the first host that did not build."""
    addresses: list[str] = []
    for entry in await resolve_way_hosts(spec.way_hosts):
        _refuse_unbuilt(entry)
        addresses += (str(network.network_address) for network in entry.addresses)
    return tuple(dict.fromkeys(addresses))


def _refuse_unbuilt(entry: ReachEntry) -> None:
    if entry.error is not None:
        raise SandboxRefusedError(f"{_NETWORK_UNAVAILABLE}: {entry.error}")
