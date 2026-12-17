"""Stack allocate-build-boot orchestration shared by the pytest fixtures.

The profile fixtures (in ``tests/conftest.py`` and the per-suite conftests) call
:func:`boot_stack` to turn a manifest builder into a live, isolated
:class:`~tai42_e2e.stack.TaiStack` for the duration of a fixture scope. Keeping the
orchestration in the harness library — rather than a conftest-local helper — lets
a per-suite conftest reuse it without importing another conftest module (two
conftests share the same basename, so a cross-conftest import is ambiguous)."""

from __future__ import annotations

import base64
import contextlib
import functools
import secrets
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from tai42_e2e import diagnostics
from tai42_e2e.harness import allocate_resources, release_resources
from tai42_e2e.seeding import seed_bootstrap_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.target import TargetStack
from tai42_e2e.topology import Infra, StackConfig, StackResources
from tai42_e2e.variants import Variants


def allocate_and_build(
    infra: Infra,
    root: Path,
    builder: Callable[[StackResources, Variants], StackConfig],
    resource_kwargs: Mapping[str, Any] | None,
    allocate_checkpoint_db: bool,
    *,
    allocate_service_pg_db: bool = False,
) -> tuple[StackResources, StackConfig]:
    """Allocate a stack's resources and render its config. A builder that raises
    (a profile whose prerequisite is missing) reaps the allocation instead of
    leaking the Redis index, the Postgres clone and the broker lease for the rest
    of the session."""
    resources = allocate_resources(
        infra,
        root,
        allocate_checkpoint_db=allocate_checkpoint_db,
        allocate_service_pg_db=allocate_service_pg_db,
        **(resource_kwargs or {}),
    )
    try:
        return resources, builder(resources, infra.variants)
    except BaseException:
        release_resources(infra, resources)
        raise


def connector_keys() -> dict[str, str]:
    """A stack's own random connector keys, as the resources a connections stack is allocated with.

    The connector settings decode them as strict standard base64, the KEK to exactly 32 bytes."""
    return {
        name: base64.b64encode(secrets.token_bytes(32)).decode()
        for name in ("connectors_kek", "connectors_state_hmac_key")
    }


def target_stack(infra: Infra) -> TargetStack:
    """The stack handle for the target this run drives."""
    if infra.target is None:
        raise RuntimeError("this run has no e2e target")
    return TargetStack(infra.target, boot_timeout=infra.settings.boot_timeout)


def seed_nothing(resources: StackResources) -> None:
    """The seeder of a stack that needs nothing written before it boots."""


@contextlib.contextmanager
def boot_seeded_stack[Seeded: str | tuple[str, str] | None](
    infra: Infra,
    root: Path,
    builder: Callable[[StackResources, Variants], StackConfig],
    seed: Callable[[StackResources], Seeded],
    *,
    resource_kwargs: Mapping[str, Any] | None = None,
    allocate_checkpoint_db: bool = False,
    allocate_service_pg_db: bool = False,
) -> Iterator[tuple[TaiStack, Seeded]]:
    """Allocate and build a stack, run ``seed`` on its resources before it boots, boot it, and yield
    ``(stack, seeded)``; the stack is torn down at exit, or at once where ``seed`` fails.

    ``seed`` gives the access-control keys it wrote, or ``None``: the stack's own clients carry its one
    key, or the first of its two, and no key where it gives none."""
    resources, config = allocate_and_build(
        infra, root, builder, resource_kwargs, allocate_checkpoint_db, allocate_service_pg_db=allocate_service_pg_db
    )
    stack = TaiStack(config, infra, resources, root)
    try:
        seeded = seed(resources)
    except BaseException:
        stack.teardown()
        raise
    stack.auth_token = seeded if seeded is None or isinstance(seeded, str) else seeded[0]
    with stack, diagnostics.track(stack):
        yield stack, seeded


def boot_stack(
    infra: Infra,
    root: Path,
    builder: Callable[[StackResources, Variants], StackConfig],
    *,
    resource_kwargs: Mapping[str, Any] | None = None,
    seed_auth: bool = False,
    allocate_checkpoint_db: bool = False,
) -> Iterator[TaiStack]:
    """Allocate, build, boot, and yield a stack; tear it down at scope end. A
    generator so a fixture ``yield from`` s it. Against a target nothing is allocated
    or built: the stack yielded addresses the target. With ``seed_auth`` the auth
    bootstrap is seeded before boot (readiness probes are denied under access control
    until the route table pins them public) and the stack carries its root key."""
    if infra.target is not None:
        with target_stack(infra) as stack:
            yield stack
        return
    seed = functools.partial(seed_bootstrap_key, infra) if seed_auth else seed_nothing
    with boot_seeded_stack(
        infra, root, builder, seed, resource_kwargs=resource_kwargs, allocate_checkpoint_db=allocate_checkpoint_db
    ) as (stack, _):
        yield stack
