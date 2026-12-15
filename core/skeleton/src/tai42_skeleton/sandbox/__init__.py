"""Sandbox feature: the disposable-execution-environment registration seam.

The :class:`~tai42_contract.sandbox.Sandbox` ABC is the contract; concrete providers
(a container runtime, a host runner in namespaces of its own) are external plugins that extend the kit
:class:`~tai42_kit.sandbox.ManagedSandbox` and register via
``@tai42_app.sandboxes.register_sandbox``. This package owns the process holder, the ONE
shared policy resolver both the kit bind and the read accessors flow through, the recovery and
the network reach a registration ends with, and the periodic reap loop.
"""

from tai42_skeleton.sandbox.policy import resolve_sandbox_policy
from tai42_skeleton.sandbox.reaper import run_sandbox_reap_loop
from tai42_skeleton.sandbox.registry import SandboxHolder, recover_and_reach_registered_sandbox

__all__ = [
    "SandboxHolder",
    "recover_and_reach_registered_sandbox",
    "resolve_sandbox_policy",
    "run_sandbox_reap_loop",
]
