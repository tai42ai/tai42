"""A variable and a sandbox profile written straight into a stack's store, as private records of their owner."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, LiteralString

from tai42_contract.sandbox.models import SandboxNetwork
from tai42_contract.sandbox_profiles import SandboxProfile
from tai42_contract.variables import Variable
from tai42_kit.settings import judged_settings_env, reset_all_settings
from tai42_skeleton.connectors.oauth.crypto import encrypt
from tai42_skeleton.db.owned_rows import ownership_column

from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres


def seed_variable(stack: TaiStack, name: str, value: str, *, owner: str, secret: bool = False) -> None:
    """Write ``owner``'s variable ``name`` holding ``value``.

    A ``secret`` one's value is sealed under the ``CONNECTORS_KEK`` the stack runs with; a stack
    with none refuses it.
    """
    now = datetime.now(UTC)
    variable = Variable(
        name=name, value=None if secret else value, secret=secret, owner=owner, created_at=now, updated_at=now
    )
    _insert(
        stack,
        "INSERT INTO variables (name, secret, value, sealed_value, ownership) VALUES (%s, %s, %s, %s, %s)",
        (name, secret, variable.value, _sealed(stack, name, value) if secret else None, ownership_column(variable)),
    )


def seed_sandbox_profile(
    stack: TaiStack,
    name: str,
    *,
    owner: str,
    idle_seconds: int,
    network: SandboxNetwork | None = None,
    cpu: float | None = None,
    memory_mb: int | None = None,
    disk_class: str | None = None,
) -> None:
    """Write ``owner``'s sandbox profile ``name``; a limit left ``None`` is the platform's own default."""
    now = datetime.now(UTC)
    profile = SandboxProfile(
        name=name,
        network=network,
        cpu=cpu,
        memory_mb=memory_mb,
        disk_class=disk_class,
        idle_seconds=idle_seconds,
        owner=owner,
        created_at=now,
        updated_at=now,
    )
    _insert(
        stack,
        "INSERT INTO sandbox_profiles (name, network, cpu, memory_mb, disk_class, idle_seconds, ownership) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (name, network, cpu, memory_mb, disk_class, idle_seconds, ownership_column(profile)),
    )


def _sealed(stack: TaiStack, name: str, value: str) -> bytes:
    """``value`` sealed as the stack seals the variable ``name``'s."""
    # The key's settings are cached: the harness's own are dropped before the stack's are read, and the stack's after.
    reset_all_settings()
    try:
        with judged_settings_env(stack.config.env):
            return encrypt(value.encode(), aad=name)
    finally:
        reset_all_settings()


def _insert(stack: TaiStack, statement: LiteralString, values: tuple[Any, ...]) -> None:
    with connect_stack_postgres(stack.resources) as conn:
        with conn.cursor() as cur:
            cur.execute(statement, values)
        conn.commit()


__all__ = ["seed_sandbox_profile", "seed_variable"]
