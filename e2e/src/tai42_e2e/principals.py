"""The principals door's acts a scenario drives on a principal no accounts provider claims: its disable, its enable
and its removal, each ending or restoring it as an administrator's act."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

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


async def ensure_human(root: ApiClient, user_id: str) -> None:
    """Create the editor-role ``human`` principal ``user_id`` through the door unless it stands."""
    standing = {row["user_id"] for row in await root.get(PRINCIPALS_PATH)}
    if user_id not in standing:
        await root.post(
            PRINCIPALS_PATH, json={"kind": "human", "user_id": user_id, "display_name": user_id, "role": "editor"}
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


async def remove_principal(api: ApiClient, principal: str, *, expect: int = 200) -> Any:
    """``api``'s caller removes ``principal``."""
    return await api.delete(f"{PRINCIPALS_PATH}/{principal}", expect=expect)


__all__ = [
    "PRINCIPALS_PATH",
    "create_principal",
    "disable_principal",
    "display_name_of",
    "enable_principal",
    "ensure_human",
    "principal_row",
    "remove_principal",
]
