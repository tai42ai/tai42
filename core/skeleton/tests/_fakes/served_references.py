"""The served-media collaborators of a test's own ``ResourceManager`` that reads no served reference."""

from __future__ import annotations

from typing import NoReturn


def no_media_of_this_deployment(_source: str) -> None:
    """Name no media: every source is some other kind."""


async def unread_served_media(_media_id: str, /, *, max_bytes: int | None) -> NoReturn:
    """Fail the test: no source it reads is a served reference."""
    raise AssertionError(f"a served media was read, bounded by {max_bytes}")
