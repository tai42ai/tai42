"""Whose reach a state template's programs and the jq library are read in, access control on, the real use check.

A program runs as its text rendered for its saver at the save. The jq library is the platform's own: a principal
whose role reads no stored file renders a template whose program calls a library def.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import TemplateValidationError, ValueValidationError
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument, WriteOrigin
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
from tai42_contract.template import TemplateEviction
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_library_testing import provider_bound

import tai42_skeleton.operations.storage as storage_ops
from tai42_skeleton.app import instance
from tai42_skeleton.app.build import build_app
from tai42_skeleton.operations import caller_view as caller_view_module
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.states import db as states_db
from tai42_skeleton.states.service import StatesService

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.jq_library_rows import install_library_rows
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.states_gate import set_states_service_gate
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
    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    set_states_service_gate(monkeypatch, configured=True)
    with tai42_app.bound(build_app()):
        records = stage_gated_stored_files(monkeypatch)
        # The refusal's caller view reads the caller's readable tags as the use check does.
        monkeypatch.setattr(caller_view_module, "readable_feature_tags", check_module.readable_feature_tags)
        service = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
        monkeypatch.setattr(instance.app._serving_core, "_states_service", service)
        with provider_bound(instance.app._jq_library):
            yield _Staged(service, records)


@pytest.fixture(autouse=True)
def _one_principal_and_no_library() -> None:
    """Each principal is its own, and the library is the stored files'."""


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
        async with bound_view("a"):
            await staged.service.put_template(_by_id("tee", "a/p"), replace=False)
        await staged.service.attach(_STATE.name, "tee", AttachBody(path=[]))
        await staged.service.replace(_STATE.name, _subject(), {"ledger": []}, origin=_ORIGIN)
        await storage_ops.upload_resource("a/h", content_text="undefined_def_x(1)")
    shared = StateOwnership(owner="a", visibility="shared", shared_with=["b"])
    staged.service._store.own_state(_STATE.name, shared)  # type: ignore[attr-defined]

    with bound_caller_identity("b"):
        result = await staged.service.eval_template_jq(_STATE.name, _subject(), "uses", {})
    assert result.value is False


async def test_a_principal_whose_role_reads_no_stored_file_renders_a_template_calling_a_library_def(
    staged: _Staged, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "def has_entries: (.ledger // []) | length > 0;"
    staged.provider.put(_LIBRARY_FILE, text.encode())
    install_library_rows(monkeypatch).own("base.jq", text)
    with bound_caller_identity("c"):
        await staged.service.put_declaration(_STATE)
        async with bound_view("c"):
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


async def test_a_replace_reads_a_sharee_s_state_with_the_sharee_s_right(staged: _Staged) -> None:
    text = json.dumps({"type": "object", "properties": {"n": {"type": "integer"}}})
    stage_stored_file(staged.records, "b/schema", text, owner="b")
    store: FakeStatesStore = staged.service._store  # type: ignore[assignment]
    with bound_caller_identity("a"):
        async with bound_view("a"):
            await staged.service.put_template(_inline("tee", _GOOD), replace=False)
    store.own_template("tee", StateTemplateOwnership(owner="a", visibility="shared", shared_with=["b"]))
    with bound_caller_identity("b"):
        by_id = {"name": "alerts", "schema": {"id": "b/schema"}, "subject_kinds": ["thread"]}
        await staged.service.put_declaration(
            StateDeclaration.model_validate({**by_id, "default_subject_kind": "thread"})
        )
        await staged.service.attach("alerts", "tee", AttachBody(path=["box"]))
    instance.app._fire_template_evicted(TemplateEviction(path="b/schema"))
    with bound_caller_identity("a"):
        async with bound_view("a"):
            await staged.service.put_template(_inline("tee", ".ledger | length > 1"), replace=True)
    assert set((await staged.service.effective_schema_for("alerts"))["properties"]) == {"n", "box"}


async def test_a_record_write_renders_its_state_s_schema_with_no_account_bound(staged: _Staged) -> None:
    schema = {"type": "object", "properties": {"ledger": {"type": "array", "maxItems": 1}}}
    stage_stored_file(staged.records, "a/schema", json.dumps(schema), owner="a")
    document = {"kind": "state-template", "name": "tee", "schema": {"id": "a/schema"}}
    with bound_caller_identity("a"):
        await staged.service.put_declaration(_STATE)
        async with bound_view("a"):
            await staged.service.put_template(StateTemplateDocument.model_validate(document), replace=False)
        await staged.service.attach(_STATE.name, "tee", AttachBody(path=["box"]))
    fresh = StatesService(store=staged.service._store)
    instance.app._fire_template_evicted(TemplateEviction(path="a/schema"))
    (rendered,) = await fresh.rendered_attachments(_STATE.name)
    assert rendered.template.schema_ == schema


@pytest.mark.parametrize(
    ("last", "cause"),
    [
        ("base", "jq: error: base/0 is not defined at <top-level>, line 1, column 65\njq: 1 compile error"),
        ("empty", "jq expression produced no output (empty pipeline)"),
    ],
)
async def test_a_sharee_s_run_that_fails_names_the_program_and_the_cause_with_nothing_of_its_text(
    staged: _Staged, monkeypatch: pytest.MonkeyPatch, last: str, cause: str
) -> None:
    library, text = install_library_rows(monkeypatch), "def base: 1;"
    staged.provider.put(_LIBRARY_FILE, text.encode())
    library.own("base.jq", text, "a")
    program = f'if ((.ledger // []) | length) > 3 then "marker 17 private" else {last} end'
    with bound_caller_identity("a"):
        await staged.service.put_declaration(_STATE)
        async with bound_view("a"):
            await staged.service.put_template(_inline("tee", program), replace=False)
        await staged.service.attach(_STATE.name, "tee", AttachBody(path=[]))
        await staged.service.replace(_STATE.name, _subject(), {"ledger": []}, origin=_ORIGIN)
    shared = StateOwnership(owner="a", visibility="shared", shared_with=["b"])
    staged.service._store.own_state(_STATE.name, shared)  # type: ignore[attr-defined]
    del library.files["base.jq"]
    instance.app._fire_template_evicted(TemplateEviction(path="jq-library", prefix=True))

    with bound_caller_identity("b"), pytest.raises(ValueValidationError) as refused:
        await staged.service.eval_template_jq(_STATE.name, _subject(), "uses", {})
    assert str(refused.value) == f"template_jq 'uses' on template 'tee' failed to evaluate: {cause}"


async def test_a_sharee_s_attach_whose_declarations_check_gives_nothing_holds_nothing_of_the_check_s_text(
    staged: _Staged,
) -> None:
    stage_stored_file(staged.records, "a/check", 'if .x == "marker 17 private" then true else empty end', owner="a")
    document = {
        "kind": "state-template",
        "name": "tee",
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}, "check": {"id": "a/check"}},
    }
    with bound_caller_identity("a"):
        async with bound_view("a"):
            await staged.service.put_template(StateTemplateDocument.model_validate(document), replace=False)
    shared = StateTemplateOwnership(owner="a", visibility="shared", shared_with=["b"])
    staged.service._store.own_template("tee", shared)  # type: ignore[attr-defined]

    with bound_caller_identity("b"):
        await staged.service.put_declaration(_STATE)
        with pytest.raises(TemplateValidationError) as refused:
            await staged.service.attach(_STATE.name, "tee", AttachBody(path=[]))
    assert str(refused.value) == (
        "template 'tee' declarations check failed to evaluate: jq expression produced no output (empty pipeline)"
    )
