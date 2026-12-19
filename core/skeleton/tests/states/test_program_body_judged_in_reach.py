"""A stored-text or library write judges the templates whose program bodies its writer reaches, as its writer.

Access control on, the real use check. A template whose body reaches the written text only through a text out
of the writer's reach is not judged by the write: it is judged where it renders, as its user, and fails there
loudly; so is a template whose by-id ``schema`` fragment is out of reach, while a reached fragment that is no JSON
object still raises. A restore renders no stored file: a template reading a restored text through one out of the
restorer's reach does not hold the row back. The jq library is the platform's own: a principal whose role reads no
stored file renders a template whose program calls a library def. A library file including a text out of the acting
principal's reach refuses neither a text write nor a ``states`` restore row: a refusal with the not-stored answer at
any link of its cause chain is judged at use.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import TemplateValidationError, ValueValidationError
from tai42_contract.states.models import AttachBody, StateDeclaration, StateTemplateDocument, WriteOrigin
from tai42_contract.template import TemplateEviction, TemplateNotFoundError
from tai42_kit.utils.data.jq_errors import JqCompileError, JqLibraryError
from tai42_kit.utils.data.jq_library import JqLibraryProvider, bind_library_provider
from tai42_kit.utils.render import SchemaBodyError

import tai42_skeleton.operations.storage as storage_ops
from tai42_skeleton.app import instance
from tai42_skeleton.app.template_write_referee import stored_text_write_referee
from tai42_skeleton.backup.jq_library_section import import_jq_library
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.backup.storage_section import _import_storage
from tai42_skeleton.jq_library.referees import JqLibraryRefereeRegistry
from tai42_skeleton.operations import ConflictError, ValidationRejectedError
from tai42_skeleton.operations import holders as holders_module
from tai42_skeleton.operations.jq_library import put_jq_library_files
from tai42_skeleton.operations.state_templates import put_state_template
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.states import backup as states_backup
from tai42_skeleton.states import db as states_db
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.service.program_compile import judged_at_use
from tai42_skeleton.storage.ownership import StoredFileOwnership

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
        monkeypatch.setattr(holders_module, "readable_feature_tags", check_module.readable_feature_tags)
        service = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
        monkeypatch.setattr(instance.app._serving_core, "_states_service", service)
        referees = JqLibraryRefereeRegistry()
        referees.register(service.jq_library_referee)
        monkeypatch.setattr(instance.app._serving_core, "_jq_library_referee_registry", referees)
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


@pytest.mark.parametrize(
    "template",
    [_by_id("tee", "b/h"), _inline("tee", '{% include "b/h" %}')],
    ids=["by-id", "inline-include"],
)
async def test_a_write_breaking_a_template_its_writer_reaches_is_refused_naming_it(
    staged: _Staged, template: Any
) -> None:
    stage_stored_file(staged.records, "b/h", _GOOD, owner="b")
    with bound_caller_identity("b"):
        await staged.service.put_template(template, replace=False)

        with pytest.raises(ConflictError) as refused:
            await storage_ops.upload_resource("b/h", content_text=_BAD_JQ)

    assert refused.value.status == 409
    assert "state template 'tee' uses 'b/h' at template_jq.uses.jq; the new text fails there" in str(refused.value)
    assert _BAD_JQ_FAULT in str(refused.value)
    assert staged.text("b/h") == _GOOD


async def test_a_write_reaching_a_template_only_through_a_text_out_of_its_writer_s_reach_lands_and_fails_at_use(
    staged: _Staged,
) -> None:
    stage_stored_file(staged.records, "a/p", '{% include "b/h" %}', owner="a")
    stage_stored_file(staged.records, "b/h", _GOOD, owner="b", visibility="shared", shared_with="*")
    with bound_caller_identity("a"):
        await staged.service.put_declaration(_STATE)
        await staged.service.put_template(_by_id("tee", "a/p"), replace=False)
        await staged.service.attach(_STATE.name, "tee", AttachBody(path=[]))
        await staged.service.replace(_STATE.name, _subject(), {"ledger": []}, origin=_ORIGIN)

    with bound_caller_identity("b"):
        await storage_ops.upload_resource("b/h", content_text=_BAD_JQ)
    assert staged.text("b/h") == _BAD_JQ

    with bound_caller_identity("a"):
        with pytest.raises(ConflictError, match=r"state template 'tee' uses 'a/p' at template_jq\.uses\.jq"):
            await storage_ops.upload_resource("a/p", content_text=_BAD_JQ)
        instance.app.storage.resource_manager.clear_cache()
        with pytest.raises(
            ValueValidationError, match=r"template_jq 'uses' on template 'tee' failed to evaluate: "
        ) as used:
            await staged.service.eval_template_jq(_STATE.name, _subject(), "uses", {})
    assert _BAD_JQ_FAULT in str(used.value)


async def test_a_restore_row_read_by_a_template_through_a_text_out_of_the_restorer_s_reach_lands(
    staged: _Staged,
) -> None:
    stage_stored_file(staged.records, "a/p", '{% include "x/h" %}', owner="a")
    stage_stored_file(staged.records, "x/h", _GOOD, owner="x", visibility="shared", shared_with=["a"])
    with bound_caller_identity("a"):
        await staged.service.put_template(_by_id("tee", "a/p"), replace=False)
    row = {
        "content_text": _BAD_JQ,
        "content_type": None,
        "ownership": StoredFileOwnership(owner="x", visibility="shared", shared_with=["a"]).model_dump(mode="json"),
    }

    with bound_caller_identity("root", is_admin=True), import_mode("overwrite"):
        report = await _import_storage({"x/h": row})

    assert report.errors == []
    assert staged.text("x/h") == _BAD_JQ


async def test_a_library_write_breaking_a_template_its_writer_reaches_is_refused_and_one_it_does_not_reach_lands(
    staged: _Staged,
) -> None:
    staged.provider.put(_LIBRARY_FILE, b"def g: 1;")
    stage_stored_file(staged.records, "a/q", "g > 0", owner="a")
    with bound_caller_identity("a"):
        await staged.service.put_template(_by_id("private-body", "a/q"), replace=False)
    with bound_caller_identity("b"):
        await staged.service.put_template(_inline("reached", "g > 0"), replace=False)

        with pytest.raises(ValidationRejectedError) as refused:
            await put_jq_library_files({})
        assert refused.value.status == 422
        assert "state template 'reached'" in str(refused.value)
        assert "private-body" not in str(refused.value)
        assert staged.text(_LIBRARY_FILE) == "def g: 1;"

        await staged.service.delete_template("reached")
        await put_jq_library_files({})

    assert _LIBRARY_FILE not in staged.provider.items


async def _store_private_fragment_template(staged: _Staged) -> None:
    """``a`` stores a template whose ``schema`` is ``a``'s private fragment ``a/frag``."""
    stage_stored_file(staged.records, "a/frag", json.dumps(_SCHEMA), owner="a")
    document = StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": "private-fragment",
            "schema": {"id": "a/frag"},
            "template_jq": {"uses": {"purpose": "input", "jq": {"content": _GOOD}}},
        }
    )
    with bound_caller_identity("a"):
        await staged.service.put_template(document, replace=False)


async def test_a_library_write_lands_over_a_template_whose_fragment_is_out_of_its_writer_s_reach(
    staged: _Staged,
) -> None:
    await _store_private_fragment_template(staged)

    with bound_caller_identity("b"):
        await put_jq_library_files({"base.jq": "def g: 1;"})

    assert staged.text(_LIBRARY_FILE) == "def g: 1;"


async def test_a_template_write_with_a_jq_file_lands_over_a_template_whose_fragment_is_out_of_its_writer_s_reach(
    staged: _Staged,
) -> None:
    await _store_private_fragment_template(staged)

    with bound_caller_identity("b"):
        await put_state_template("other", _inline("other", "t_one > 0").model_dump(by_alias=True), jq="def t_one: 1;")

    assert staged.text("jq-library/state-templates/other.jq") == "def t_one: 1;"


async def test_an_admin_s_library_restore_lands_over_a_template_whose_fragment_is_out_of_the_restorer_s_reach(
    staged: _Staged,
) -> None:
    await _store_private_fragment_template(staged)

    with bound_caller_identity("root", is_admin=True), import_mode("overwrite"):
        report = await import_jq_library({"version": 3, "files": {"files/base.jq": "def g: 1;"}})

    assert report.errors == []
    assert staged.text(_LIBRARY_FILE) == "def g: 1;"


async def test_a_library_write_over_a_template_whose_reached_fragment_is_no_json_object_raises(
    staged: _Staged,
) -> None:
    await _store_private_fragment_template(staged)
    staged.provider.put("a/frag", b"[]")
    instance.app.storage.resource_manager.clear_cache()

    with bound_caller_identity("a"), pytest.raises(SchemaBodyError, match=r"rendered to a list, not a JSON object"):
        await put_jq_library_files({"base.jq": "def g: 1;"})

    assert _LIBRARY_FILE not in staged.provider.items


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


def _library_including(staged: _Staged, text_id: str) -> None:
    """The library file ``base.jq`` includes ``text_id``; the library is read again at its next use."""
    staged.provider.put(_LIBRARY_FILE, f'def x: "{{% include "{text_id}" %}}";'.encode())
    instance.app._fire_template_evicted(TemplateEviction(path="jq-library", prefix=True))


async def test_a_text_write_lands_over_a_template_whose_library_includes_a_text_out_of_its_writer_s_reach(
    staged: _Staged,
) -> None:
    stage_stored_file(staged.records, "a/secret", "1", owner="a")
    stage_stored_file(staged.records, "b/t", _GOOD, owner="b")
    document = StateTemplateDocument.model_validate(
        {
            "kind": "state-template",
            "name": "tee",
            "schema": _SCHEMA,
            "declarations": {"schema": {"type": "object"}, "check": {"content": '{% include "b/t" %}'}},
        }
    )
    with bound_caller_identity("b"):
        await staged.service.put_template(document, replace=False)
    _library_including(staged, "a/secret")

    with bound_caller_identity("b"):
        judgment = await stored_text_write_referee("b/t", _GOOD)
        assert await judgment() == []


async def test_a_states_restore_lands_a_template_whose_library_includes_a_text_out_of_the_restorer_s_reach(
    staged: _Staged, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(states_backup, "states_store_configured", lambda: True)
    stage_stored_file(staged.records, "a/secret", "1", owner="a")
    _library_including(staged, "a/secret")
    payload = {
        "version": 2,
        "templates": [_inline("tee", _GOOD).model_dump(by_alias=True)],
        "declarations": [],
        "attachments": [],
        "aliases": [],
        "records": [],
    }

    with bound_caller_identity("b"), import_mode("overwrite"):
        report = await states_backup.import_states(payload)

    assert report.errors == []
    assert await staged.service.get_template("tee") is not None


def _chain(*errors: BaseException) -> BaseException:
    """``errors[0]``, each error caused by the next."""
    for error, cause in itertools.pairwise(errors):
        error.__cause__ = cause
    return errors[0]


def _self_caused(error: BaseException) -> BaseException:
    """``error`` as its own cause, the chain ``raise error from error`` leaves."""
    error.__cause__ = error
    return error


@pytest.mark.parametrize(
    ("refusal", "judged"),
    [
        (
            _chain(TemplateValidationError("t"), JqLibraryError("library"), TemplateNotFoundError("a/secret")),
            True,
        ),
        (_chain(TemplateValidationError("t"), TemplateNotFoundError("a/secret")), True),
        (_chain(TemplateValidationError("t"), JqLibraryError("library")), False),
        (_chain(TemplateValidationError("t"), JqCompileError("compile")), False),
        (_chain(TemplateValidationError("t"), _self_caused(JqLibraryError("library"))), False),
    ],
    ids=["through-the-library", "direct", "library-build-refusal", "compile-refusal", "cyclic-chain"],
)
def test_a_refusal_is_judged_at_use_where_the_not_stored_answer_is_any_link_of_its_cause_chain(
    refusal: TemplateValidationError, judged: bool
) -> None:
    assert judged_at_use(refusal) is judged
