"""What a create refuses of its spec before anything is written: the operator's policy, then the provider's facets."""

from __future__ import annotations

import uuid

from tai42_contract.sandbox import (
    ProviderCapabilities,
    SandboxPolicy,
    SandboxSessionSpec,
    SandboxSpecRejectedError,
    isolation_strength,
    network_openness,
)

from tai42_kit.sandbox.markers import MARKER_SANDBOX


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


def check_offered(spec: SandboxSessionSpec, capabilities: ProviderCapabilities, *, egress_allow_list: bool) -> None:
    """Refuse a policy-resolved ``spec`` that needs a facet ``capabilities`` does not offer.

    ``egress_allow_list`` is whether the deployment sets one.
    """
    if spec.network not in capabilities.tiers:
        raise SandboxSpecRejectedError(f"this provider does not enforce the network tier {spec.network}")
    if spec.network == "egress" and egress_allow_list and not capabilities.egress_allow_list:
        raise SandboxSpecRejectedError("this provider cannot enforce an egress allow-list")
    if spec.isolation not in capabilities.isolation:
        raise SandboxSpecRejectedError(f"this provider does not reach the isolation {spec.isolation}")
    caps = [name for name in ("cpu", "memory_mb") if getattr(spec, name) is not None]
    if caps and not capabilities.caps:
        raise SandboxSpecRejectedError(f"this provider does not enforce the resource caps {', '.join(caps)}")
    if spec.env and not capabilities.create_env:
        raise SandboxSpecRejectedError("this provider does not carry a session's env")
    if spec.prepared_environment is not None and capabilities.environment is None:
        raise SandboxSpecRejectedError("provider cannot honor prepared_environment: it prepares no environment")
