"""The display names of the principals who own publications, with no principal row of theirs."""

from __future__ import annotations

import pytest

from tai42_skeleton.operations.publications import reads, views

_NAMES = {"alice": "Alice", "bob": "Bob"}


def name_the_owners(monkeypatch: pytest.MonkeyPatch) -> None:
    """``alice`` is shown as Alice and ``bob`` as Bob; every other principal has no row."""

    async def every_name() -> dict[str, str]:
        return _NAMES

    async def one_name(user_id: str) -> str:
        return _NAMES.get(user_id, user_id)

    monkeypatch.setattr(reads, "principal_display_names", every_name)
    monkeypatch.setattr(views, "shown_principal_name", one_name)
