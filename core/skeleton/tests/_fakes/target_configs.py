"""A deployment whose targets have no config row."""

from __future__ import annotations


class NoTargetConfigs:
    async def get(self, target_kind: str, target_name: str) -> None:
        return None
