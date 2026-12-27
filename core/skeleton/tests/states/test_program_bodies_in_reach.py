"""Whose reach a state template's programs and the jq library are read in, access control on, the real use check.

A program runs as its text rendered for its saver at the save. The jq library is the platform's own: a principal
whose role reads no stored file renders a template whose program calls a library def.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument, WriteOrigin
from tai42_contract.template import TemplateEviction
from tai42_kit.utils.data.jq_library import JqLibraryProvider, bind_library_provider

import tai42_skeleton.operations.storage as storage_ops
from tai42_skeleton.app import instance
from tai42_skeleton.operations import caller_view as caller_view_module
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.states import db as states_db
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .fake_service_store import FakeStatesStore, _subject

_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}
_GOOD = "(.ledger // []) | length > 0"
_BAD_JQ = "undefined_def_x(1)"
_LIBRARY_FILE = "jq-library/files/base.jq"
_BAD_JQ_FAULT = "undefined_def_x/1 is not defined"
_ORIGIN = WriteOrigin(consumer="c")
pytestmark = pytest.mark.usefixtures("door_context")

_STATE = StateDeclaration(
    name="alerts",
    schema={"type": "object", "properties": {"n": {"type": "integer"}}},
    subject_kinds=["thread"],
    default_subject_kind="thread",
)


class _Staged:
    """The installed service, the stored files' records and the provider."""

    def __init__(self, service: StatesService, records: MemoryStoredFileOwnership) -> None:
        self.service = service
        self.records = records

    @property
    def provider(self) -> InMemoryBytesStorage:
        provider = instance.app.storage.provider
        assert isinstance(provider, InMemoryBytesStorage)
        return provider

    def text(self, resource_id: str) -> str:
        return self.provider.stored(resource_id).decode("utf-8")


@contextmanager
def _staged(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Staged]:
    for module in (states_db, service_mod):
        monkeypatch.setattr(module, "states_store_configured", lambda: True)
    with tai42_app.bound(instance.build_app()):
        records = stage_gated_stored_files(monkeypatch)
        # The refusal's caller view reads the caller's readable tags as the use check does.
        monkeypatch.setattr(caller_view_module, "readable_feature_tags", check_module.readable_feature_tags)
        service = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
        monkeypatch.setattr(instance.app._serving_core, "_states_service", service)
        replaced: JqLibraryProvider = bind_library_provider(instance.app._jq_library)
        try:
            yield _Staged(service, records)
        finally:
            bind_library_provider(replaced)


@pytest.fixture
def staged(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Staged]:
    with _staged(monkeypatch) as installed:
        yield installed


def _by_id(name: str, resource_id: str) -> StateTemplateDocument:
    return StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": name,
            "schema": _SCHEMA,
            "template_jq": {"uses": {"purpose": "input", "jq": {"id": resource_id}}},
        }
    )


def _inline(name: str, program: str) -> StateTemplateDocument:
    return StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": name,
            "schema": _SCHEMA,
            "template_jq": {"uses": {"purpose": "input", "jq": {"content": program}}},
        }
    )


async def test_a_program_runs_as_its_text_rendered_for_its_saver_whatever_becomes_of_what_it_included(
    staged: _Staged,
) -> None:
    stage_stored_file(staged.records, "a/p", '{% include "a/h" %}', owner="a")
    stage_stored_file(staged.records, "a/h", _GOOD, owner="a")
    with bound_caller_identity("a"):
        await staged.service.put_declaration(_STATE)
        await staged.service.put_template(_by_id("tee", "a/p"), replace=False)
        await staged.service.attach(_STATE.name, "tee", AttachBody(path=[]))
        await staged.service.replace(_STATE.name, _subject(), {"ledger": []}, origin=_ORIGIN)
        await storage_ops.upload_resource("a/h", content_text="undefined_def_x(1)")

    with bound_caller_identity("b"):
        result = await staged.service.eval_template_jq(_STATE.name, _subject(), "uses", {})
    assert result.value is False


async def test_a_principal_whose_role_reads_no_stored_file_renders_a_template_calling_a_library_def(
    staged: _Staged, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged.provider.put(_LIBRARY_FILE, b"def has_entries: (.ledger // []) | length > 0;")
    with bound_caller_identity("c"):
        await staged.service.put_declaration(_STATE)
        await staged.service.put_template(_inline("tee", "has_entries"), replace=False)
        await staged.service.attach(_STATE.name, "tee", AttachBody(path=[]))
        await staged.service.replace(_STATE.name, _subject(), {"ledger": [{"id": "a"}]}, origin=_ORIGIN)

    async def _no_storage_tag(tags: Any) -> frozenset[str]:
        return frozenset(tag for tag in tags if tag != "storage")

    monkeypatch.setattr(check_module, "readable_feature_tags", _no_storage_tag)
    instance.app._fire_template_evicted(TemplateEviction(path="jq-library", prefix=True))
    staged.provider.calls.clear()
    with bound_caller_identity("c"):
        result = await staged.service.eval_template_jq(_STATE.name, _subject(), "uses", {})
    assert result.value is True
    assert ("load", _LIBRARY_FILE) in staged.provider.calls
