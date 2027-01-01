"""What the media formats' suites share: the two lists of conversions, their doors and a converting preset."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from tai42_e2e.httpapi import ApiClient

#: The list for everyone, which administrators set, and the caller's own.
FOR_EVERYONE = "/api/media-formats/conversions"
OWN = "/api/media-formats/my-conversions"

PDF = "application/pdf"
PNG = "image/png"
JPEG = "image/jpeg"
TEXT = "text/plain"


def pair_path(conversions: str, from_format: str, to_format: str) -> str:
    """The address of a pair in the list ``conversions`` names."""
    return f"{conversions}/{quote(from_format, safe='')}/{quote(to_format, safe='')}"


async def declare(
    api: ApiClient,
    conversions: str,
    tool: str,
    from_format: str,
    to_format: str = TEXT,
    *,
    expect: int = 200,
    **members: Any,
) -> dict[str, Any]:
    """Declare in the list ``conversions`` names that ``tool`` turns ``from_format`` into ``to_format``."""
    body = {"from_format": from_format, "to_format": to_format, "tool": tool, **members}
    return await api.post(conversions, json=body, expect=expect)


async def set_default(
    api: ApiClient, conversions: str, tool: str, from_format: str, to_format: str = TEXT, *, expect: int = 200
) -> dict[str, Any]:
    """Make ``tool`` the default of the pair."""
    path = f"{pair_path(conversions, from_format, to_format)}/default"
    return await api.put(path, json={"tool": tool}, expect=expect)


async def remove(
    api: ApiClient, conversions: str, tool: str, from_format: str, to_format: str = TEXT, *, expect: int = 200
) -> dict[str, Any]:
    """Remove ``tool`` from the pair."""
    return await api.delete(f"{pair_path(conversions, from_format, to_format)}/{tool}", expect=expect)


async def listed(api: ApiClient, *, owner: str | None) -> list[dict[str, Any]]:
    """The conversions of ``owner``'s list the caller reads, ``None`` for everyone's."""
    return [row for row in (await api.get(FOR_EVERYONE))["items"] if row["owner"] == owner]


async def defaults_by_tool(
    api: ApiClient, from_format: str, to_format: str = TEXT, *, owner: str | None
) -> dict[str, bool]:
    """Each tool of the pair in ``owner``'s list to whether it is the default."""
    return {
        row["tool"]: row["is_default"]
        for row in await listed(api, owner=owner)
        if (row["from_format"], row["to_format"]) == (from_format, to_format)
    }


async def create_converting_preset(api: ApiClient, name: str) -> None:
    """The caller's private preset ``name`` over the fixture tool that converts to text."""
    await api.post(
        "/api/presets",
        json={"name": name, "base_tool": "e2e_convert_to_text", "description": "converts to text", "fixed_kwargs": {}},
    )


async def share_with_everyone(api: ApiClient, preset: str) -> None:
    """The caller shares their preset with everyone."""
    await api.post(f"/api/presets/{preset}/share", json={"with": "*"})


async def export_media_formats(api: ApiClient) -> dict[str, Any]:
    """The backup document holding the ``media_formats`` section alone."""
    exported = await api.request_raw("POST", "/api/backup/export", json={"sections": ["media_formats"]})
    assert exported.status_code == 200, exported.text
    return exported.json()


async def exported_conversions(api: ApiClient) -> list[dict[str, Any]]:
    """Every conversion of every list, as a backup holds them."""
    return (await export_media_formats(api))["sections"]["media_formats"]


__all__ = [
    "FOR_EVERYONE",
    "JPEG",
    "OWN",
    "PDF",
    "PNG",
    "TEXT",
    "create_converting_preset",
    "declare",
    "defaults_by_tool",
    "export_media_formats",
    "exported_conversions",
    "listed",
    "remove",
    "set_default",
    "share_with_everyone",
]
