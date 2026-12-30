"""The principals door's acts a scenario drives: a principal's creation, and its disable, its enable and its removal,
each ending or restoring it as an administrator's act."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from tai42_contract.accounts import OwnedChoice

from tai42_e2e.httpapi import ApiClient

#: The principals door's collection; one principal is ``<path>/<user_id>``.
PRINCIPALS_PATH = "/api/auth/principals"


async def create_principal(
    root: ApiClient, uniq: Callable[[str], str], *, kind: str, role: str = "editor", user_id: str | None = None
) -> tuple[str, str]:
    """A principal of ``kind`` holding ``role``, created through the door: its id and its display name."""
    display_name = user_id or uniq(kind)
    body: dict[str, Any] = {"kind": kind, "display_name": display_name, "role": role}
    if user_id is not None:
        body["user_id"] = user_id
    created = await root.post(PRINCIPALS_PATH, json=body)
    return str(created["user_id"]), display_name


async def ensure_humans(root: ApiClient, roles: Mapping[str, str]) -> None:
    """Create each ``human`` principal of ``roles`` (its id to the role it holds) through the door unless it stands."""
    standing = {row["user_id"] for row in await root.get(PRINCIPALS_PATH)}
    for user_id, role in roles.items():
        if user_id not in standing:
            await root.post(
                PRINCIPALS_PATH, json={"kind": "human", "user_id": user_id, "display_name": user_id, "role": role}
            )


async def ensure_human(root: ApiClient, user_id: str) -> None:
    """Create the editor-role ``human`` principal ``user_id`` through the door unless it stands."""
    await ensure_humans(root, {user_id: "editor"})


async def ensure_members_principals(
    root: ApiClient, members: Mapping[str, Sequence[str]], *, admins: Collection[str] = ()
) -> None:
    """Create every principal of ``members`` (a member id to its principal ids) through the door unless it stands:
    those in ``admins`` administrators, every other an editor."""
    await ensure_humans(
        root,
        {
            principal: "admin" if principal in admins else "editor"
            for principals in members.values()
            for principal in principals
        },
    )


async def principal_row(api: ApiClient, principal: str) -> dict[str, Any]:
    """The row the principals door lists for ``principal``."""
    (row,) = [row for row in await api.get(PRINCIPALS_PATH) if row["user_id"] == principal]
    return row


async def display_name_of(api: ApiClient, principal: str) -> str:
    """The display name the principals door lists for ``principal``."""
    return str((await principal_row(api, principal))["display_name"])


async def disable_principal(api: ApiClient, principal: str, *, expect: int = 200) -> Any:
    """``api``'s caller disables ``principal``."""
    return await api.put(f"{PRINCIPALS_PATH}/{principal}", json={"disabled": True}, expect=expect)


async def enable_principal(api: ApiClient, principal: str, *, expect: int = 200) -> Any:
    """``api``'s caller enables ``principal`` again."""
    return await api.put(f"{PRINCIPALS_PATH}/{principal}", json={"disabled": False}, expect=expect)


async def remove_principal(
    api: ApiClient, principal: str, *, owned: OwnedChoice | None = None, expect: int = 200
) -> Any:
    """``api``'s caller removes ``principal``, ``owned`` the choice over what it owns; ``None`` names none."""
    body = None if owned is None else {"owned": owned}
    return await api.delete(f"{PRINCIPALS_PATH}/{principal}", json=body, expect=expect)


__all__ = [
    "PRINCIPALS_PATH",
    "create_principal",
    "disable_principal",
    "display_name_of",
    "enable_principal",
    "ensure_human",
    "ensure_humans",
    "ensure_members_principals",
    "principal_row",
    "remove_principal",
]
