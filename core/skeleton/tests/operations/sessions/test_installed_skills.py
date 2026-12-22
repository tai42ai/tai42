"""The installed skills listing: read in process from the live manifest's ``skills`` section."""

from __future__ import annotations

import asyncio
from typing import Any

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.sessions.installed_skills import list_skills

_GUIDE = {"name": "writing-guide", "version": "1.2.0", "description": "House writing style."}
_CHECKS = {"name": "review-checks", "version": "0.3.1", "description": ""}


def _listed_in_app(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    async def run() -> list[dict[str, Any]]:
        async with instance.app.app_context(Manifest.model_validate(manifest)):
            return await list_skills()

    return asyncio.run(run())


def test_the_listing_reads_each_manifest_entry_in_its_order() -> None:
    assert _listed_in_app({"skills": [_GUIDE, _CHECKS]}) == [_GUIDE, _CHECKS]


def test_the_listing_with_no_skill_installed_is_empty() -> None:
    assert _listed_in_app({}) == []
