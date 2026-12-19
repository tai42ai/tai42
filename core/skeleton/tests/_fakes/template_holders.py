"""Template-delete referees for the delete doors' tests: a hook and a preset naming ``jq/gate``.

:func:`app_held_templates` is the held check a test's own ``ResourceManager`` reads: the app's
referee registry, resolved at call time as the app's own manager resolves it. :func:`app_held_through_store`
is the delete check through the store and :func:`app_write_referee` the write check: the platform's own, as
the app's own manager reads them.
"""

from __future__ import annotations

from collections.abc import Awaitable

import pytest
from tai42_contract.errors import UnavailableError
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.app import instance
from tai42_skeleton.app.jq_library_holds import library_holders_of
from tai42_skeleton.app.template_write_referee import stored_text_write_referee
from tai42_skeleton.operations import OperationFailedError
from tai42_skeleton.template.delete_referees import TemplateDeleteRefereeRegistry
from tai42_skeleton.template.store_writes import WriteJudgment
from tai42_skeleton.tools import holder_kinds

from .owned_records import FixtureRecord, registered_records

HELD_ID = "jq/gate"

HOOK_HOLDER = holder_kinds.HOOK.holder(
    name="h",
    locator={"template": HELD_ID, "site": "condition"},
    summary="hook 'h' names 'jq/gate' at condition",
)
PRESET_HOLDER = holder_kinds.PRESET.holder(
    name="p",
    locator={"template": HELD_ID, "site": "system_prompt"},
    summary="preset 'p' names 'jq/gate' at system_prompt",
)

HELD_TEMPLATE_REFUSAL = (
    "file jq/gate cannot be deleted — held by:\n"
    "- hook 'h' names 'jq/gate' at condition\n"
    "- preset 'p' names 'jq/gate' at system_prompt\n"
    "remove those references first"
)
HELD_DIRECTORY_REFUSAL = (
    "directory 'jq' cannot be deleted — held by:\n"
    "- hook 'h' names 'jq/gate' at condition\n"
    "- preset 'p' names 'jq/gate' at system_prompt\n"
    "remove those references first"
)
HELD_HOLDERS = [HOOK_HOLDER.model_dump(), PRESET_HOLDER.model_dump()]

STORED_PRESET_FAULT = OperationFailedError("stored preset 'p': its tool arguments cannot be read")
STORE_UNAVAILABLE_FAULT = UnavailableError("the store a referee reads is unavailable")


def app_held_templates() -> Awaitable[dict[str, list[ReferenceHolder]]]:
    """Every held stored id with its holders, as the app's live referee registry answers."""
    return instance.app._template_delete_referee_registry.held_templates()


def app_held_through_store(ids: frozenset[str]) -> Awaitable[dict[str, list[ReferenceHolder]]]:
    """The holders of each of ``ids`` through the store, keyed by id, as the app's own manager reads it."""
    return library_holders_of(ids)


def app_write_referee(template_id: str, content: str | bytes) -> Awaitable[WriteJudgment]:
    """The judgment of ``content`` at ``template_id``, its records read, as the app's own manager reads it."""
    return stored_text_write_referee(template_id, content)


async def hook_referee() -> dict[str, list[ReferenceHolder]]:
    return {HELD_ID: [HOOK_HOLDER]}


async def preset_referee() -> dict[str, list[ReferenceHolder]]:
    return {HELD_ID: [PRESET_HOLDER]}


async def value_error_referee() -> dict[str, list[ReferenceHolder]]:
    raise ValueError("bad value 'x'")


async def stored_preset_fault_referee() -> dict[str, list[ReferenceHolder]]:
    raise STORED_PRESET_FAULT


async def store_unavailable_referee() -> dict[str, list[ReferenceHolder]]:
    raise STORE_UNAVAILABLE_FAULT


def held_records_shared_with_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Store the hook ``h`` and the preset ``p`` the holders are, enabled and shared with everyone."""
    shared = FixtureRecord(owner="maker", visibility="shared", shared_with="*")
    registered_records(monkeypatch, {"hooks": {"h": shared}, "presets": {"p": shared}})


def fresh_referees(monkeypatch: pytest.MonkeyPatch) -> TemplateDeleteRefereeRegistry:
    """Install an empty template-delete referee registry on the app for one test, opened as a start opens it."""
    registry = TemplateDeleteRefereeRegistry()
    registry.open()
    monkeypatch.setattr(instance.app._serving_core, "_template_delete_referee_registry", registry)
    return registry


def hold_jq_gate(monkeypatch: pytest.MonkeyPatch) -> TemplateDeleteRefereeRegistry:
    """A registry whose hook ``h`` and preset ``p`` name ``jq/gate``, both records the caller reads."""
    held_records_shared_with_everyone(monkeypatch)
    registry = fresh_referees(monkeypatch)
    registry.register(hook_referee)
    registry.register(preset_referee)
    return registry
