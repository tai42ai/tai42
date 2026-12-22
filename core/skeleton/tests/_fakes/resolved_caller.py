"""The request caller an operation module resolves, fixed to an administrator or an editor."""

from __future__ import annotations

import pytest
from tai42_contract.access_control.models import AccessPolicy

from tai42_skeleton.operations._authority import Caller


def _resolve_caller_as(monkeypatch: pytest.MonkeyPatch, caller: Caller, modules: tuple[object, ...]) -> None:
    async def _resolve() -> Caller:
        return caller

    for module in modules:
        monkeypatch.setattr(module, "resolve_caller", _resolve)


def resolve_caller_as_admin(monkeypatch: pytest.MonkeyPatch, *modules: object) -> None:
    """Make each of ``modules`` resolve its caller as the administrator ``admin1``, holding every scope."""
    admin = Caller(caller_id="admin1", policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)
    _resolve_caller_as(monkeypatch, admin, modules)


def resolve_caller_as_editor(monkeypatch: pytest.MonkeyPatch, *modules: object) -> None:
    """Make each of ``modules`` resolve its caller as the non-administrator ``editor1``, holding ``read``."""
    editor = Caller(caller_id="editor1", policy=AccessPolicy(scopes=["read"]), is_admin=False, owner_claim=None)
    _resolve_caller_as(monkeypatch, editor, modules)
