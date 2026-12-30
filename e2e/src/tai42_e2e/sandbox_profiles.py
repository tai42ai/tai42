"""A stack's sandbox profiles through their door: one a case makes, and the idle time of the default one."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tai42_contract.sandbox_profiles import DEFAULT_SANDBOX_PROFILE

from tai42_e2e.httpapi import ApiClient

#: The profiles' path.
SANDBOX_PROFILES_PATH = "/api/sandbox/profiles"


def sandbox_profile_path(name: str, act: str = "") -> str:
    """The path of the profile ``name``, or of its ``act``: ``/share`` or ``/unshare``."""
    return f"{SANDBOX_PROFILES_PATH}/{name}{act}"


_DEFAULT_PATH = sandbox_profile_path(DEFAULT_SANDBOX_PROFILE)


async def create_sandbox_profile(
    admin: ApiClient, uniq: Callable[[str], str], *, shared_with: list[str] | None = None, **limits: Any
) -> str:
    """A profile of ``limits`` made by ``admin``, its own or shared with the principals ``shared_with``; its name."""
    name = uniq("profile")
    body = {"name": name, "idle_seconds": 1800, "with": shared_with, **limits}
    await admin.post(SANDBOX_PROFILES_PATH, json=body, expect=201)
    return name


async def set_default_idle_seconds(admin: ApiClient, seconds: int) -> int:
    """Set the idle time every session opened under no named profile takes from now on; the one it replaced."""
    replaced = int((await admin.get(_DEFAULT_PATH))["idle_seconds"])
    await admin.put(_DEFAULT_PATH, json={"idle_seconds": seconds})
    return replaced


__all__ = ["SANDBOX_PROFILES_PATH", "create_sandbox_profile", "sandbox_profile_path", "set_default_idle_seconds"]
