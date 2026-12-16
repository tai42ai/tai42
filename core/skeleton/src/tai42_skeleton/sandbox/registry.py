"""Sandbox registration — the impl body behind the ``app.sandboxes`` facet.

Mirrors :class:`~tai42_skeleton.backend.registry.BackendHolder`: holds the process's
single registered :class:`~tai42_contract.sandbox.Sandbox` provider. A provider registers
through the ``@tai42_app.sandboxes.register_sandbox`` decorator, which instantiates it AND
binds the operator-resolved :class:`~tai42_contract.sandbox.SandboxPolicy` onto the
instance via the kit ``bind_policy`` — the ONLY path the policy reaches the kit
session-create chokepoint, since the kit cannot read ``CoreSettings``. Acquisition is the
raising ``require`` chokepoint; the nullable ``sandbox`` read is status-only and never
gates execution. Unlike the backend holder there is NO ``launch`` verb — a sandbox is not
launched at boot, its sessions are created on demand by consumers.

A registration runs as the provider module is imported, where nothing can be awaited: its async
half, the provider's recovery and then the network reach's build and apply, is
:func:`recover_and_reach_registered_sandbox`, run once the generation the provider registered into
serves, whose committed agent kinds are then the ones installed.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import cast

from tai42_contract.app import tai42_app
from tai42_contract.sandbox import Sandbox, SandboxUnavailableError
from tai42_kit.sandbox import ManagedSandbox, apply_reach
from tai42_kit.sandbox.interval_acts import act_on_each

from tai42_skeleton.sandbox.policy import resolve_sandbox_policy
from tai42_skeleton.sessions.kind_registry import installed_kinds


def installed_engine_hosts() -> dict[str, Callable[[], object]]:
    """Each committed agent kind's engine-hosts declaration, by the kind's name."""
    return {installed.kind.name: installed.kind.engine_hosts for installed in installed_kinds()}


def registered_managed_sandbox() -> ManagedSandbox | None:
    """The registered provider, which the registration admits only as a :class:`ManagedSandbox`; ``None`` with none."""
    return cast("ManagedSandbox | None", tai42_app.sandboxes.sandbox)


async def recover_and_reach_registered_sandbox() -> None:
    """Reconcile the registered provider's ledger with its objects, then build and apply the reach; nothing with none.

    The reach is built and applied whatever the recovery did, so no reload keeps the reach of a setting
    value it no longer holds. A recovery or an apply that fails raises, both failures together, once
    both ran: the boot fails on it.
    """
    sandbox = registered_managed_sandbox()
    if sandbox is None:
        return
    acts: dict[str, Callable[[], Awaitable[list[str]]]] = {
        "the recovery": sandbox.recover_orphans,
        "the reach's build and apply": functools.partial(apply_reach, sandbox, installed_engine_hosts, tick=False),
    }

    async def run(name: str, made: list[str]) -> None:
        made.extend(await acts[name]())

    await act_on_each(acts, run, label=str, what="the sandbox's registration")


class SandboxHolder:
    """Holds the process's single registered :class:`Sandbox` provider instance."""

    def __init__(self) -> None:
        """Start with no sandbox provider registered."""
        self._sandbox: Sandbox | None = None

    @property
    def sandbox(self) -> Sandbox | None:
        """The registered sandbox provider instance, or ``None`` when none has been registered."""
        return self._sandbox

    def register_sandbox(self, cls: type[Sandbox]) -> type[Sandbox]:
        """Instantiate and store ``cls`` as the provider, binding the resolved policy.

        The scalar slot holds exactly one provider. Re-registering the SAME provider
        (identified by module + qualname) is tolerated (last-write-wins): the importer's
        ``find_spec`` + submodule reload legitimately imports one provider module twice,
        and the reload re-executes the class body — a distinct class OBJECT that names the
        same provider — so a same-provider re-register is benign and re-instantiates +
        re-binds the policy rather than raising. A DIFFERENT provider arriving while one
        is bound is a genuine conflict (two modules claiming the scalar slot) and fails
        loudly. The resolved :class:`SandboxPolicy` is bound onto the instance via the kit
        ``bind_policy`` so the kit session-create chokepoint holds it; a provider that
        does not extend :class:`ManagedSandbox` cannot carry the bind and is refused here
        rather than silently unenforced.
        """
        if self._sandbox is not None and (
            (type(self._sandbox).__module__, type(self._sandbox).__qualname__) != (cls.__module__, cls.__qualname__)
        ):
            raise RuntimeError(
                f"a sandbox provider is already registered ({type(self._sandbox).__module__}."
                f"{type(self._sandbox).__qualname__}); the scalar sandbox slot holds exactly one"
            )
        instance = cls()
        if not isinstance(instance, ManagedSandbox):
            raise TypeError(
                f"sandbox provider {cls.__module__}.{cls.__qualname__} must extend "
                "tai42_kit.sandbox.ManagedSandbox so the operator policy binds onto it"
            )
        instance.bind_policy(resolve_sandbox_policy())
        self._sandbox = instance
        return cls

    def require(self) -> Sandbox:
        """Return the registered provider or raise :class:`SandboxUnavailableError`.

        The ONE acquisition chokepoint every consumer reaches — a constant-message,
        loud raise naming the manifest field when no provider backs the slot, never a
        silent ``None``.
        """
        if self._sandbox is None:
            raise SandboxUnavailableError(
                "no sandbox provider is registered: set the manifest 'sandbox_module' scalar slot "
                "to a package that registers one"
            )
        return self._sandbox
