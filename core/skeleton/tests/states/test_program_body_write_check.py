"""A stored-text write that a saved state template's program body would refuse is refused at every write door.

A state template names stored texts as by-id program bodies (``declarations.check``,
``template_jq.<name>.jq``, ``reconcile.orphans|close|input.check``); its save renders and compiles
each body. A write of such a text is judged by the same compile, with the new content in the
written text's place wherever the body reads it, as the body itself or through ``{% include %}`` at
any depth: content a template refuses is a ``409`` naming the template, the site and the compile's
refusal, and nothing is written or broadcast. Content every template accepts, and any content for
a text no program body reads, is written as before.

Driven through every write door (the templates upload, the storage upload as text and as base64,
and the backup restore of the storage section) against a REAL :class:`ResourceManager` over an
in-memory provider and a :class:`StatesService` over the fake states store, installed on the app
the doors and the platform's stored-text write referee read.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.compute import compute_pool
from tai42_kit.utils.data import jq_util
from tai42_kit.utils.data.jq_worker import compile_job

import tai42_skeleton.operations.storage as storage_ops
import tai42_skeleton.operations.templates as templates_ops
from tai42_skeleton.operations import ConflictError, OperationFailedError, ValidationRejectedError
from tai42_skeleton.operations import state_templates as state_templates_ops
from tai42_skeleton.states import db as states_db

from .._fakes.stored_programs import InstalledPrograms, install_stored_programs, restore_backup, storage_rows

# An admin caller reads every holder by name, so each refusal is asserted in full.
pytestmark = pytest.mark.usefixtures("admin_caller")

_INPUT = "programs/any-due.jq"
_CHECK = "programs/check.jq"
_ORPHANS = "programs/orphans.jq"
_INPUT_CHECK = "programs/input-check.jq"
_FREE = "notes/free.txt"
_NESTED = "programs/nested.jq"
_PART_A = "parts/a.jq"
_PART_B = "parts/b.jq"
_GOOD_INPUT = "(.ledger // []) | length > 0"
_BAD_JQ = ".ledger | ("
_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}

_INPUT_TEMPLATE = {"schema": _SCHEMA, "template_jq": {"any_due": {"purpose": "input", "jq": {"id": _INPUT}}}}
_NESTED_TEMPLATE = {"schema": _SCHEMA, "template_jq": {"any_due": {"purpose": "input", "jq": {"id": _NESTED}}}}
_CHECK_AND_RECONCILE_TEMPLATE = {
    "schema": _SCHEMA,
    "declarations": {"schema": {"type": "object"}, "check": {"id": _CHECK}},
    "reconcile": {
        "orphans": {"id": _ORPHANS},
        "close": {"content": "[]"},
        "input": {"schema": {"type": "object"}, "check": {"id": _INPUT_CHECK}},
    },
}


@pytest.fixture
async def installed(monkeypatch: pytest.MonkeyPatch) -> InstalledPrograms:
    """The stored programs, a real manager over them, and template ``t`` saved naming ``_INPUT`` as an input program."""
    programs = install_stored_programs(
        monkeypatch,
        {
            _INPUT: _GOOD_INPUT,
            _CHECK: "true",
            _ORPHANS: "[]",
            _INPUT_CHECK: "true",
            _FREE: "free",
            _NESTED: f'{{% include "{_PART_A}" %}}',
            _PART_A: f'{{% include "{_PART_B}" %}}',
            _PART_B: _GOOD_INPUT,
        },
    )
    await state_templates_ops.put_state_template("t", _INPUT_TEMPLATE)
    programs.bus.publish_calls.clear()
    return programs


async def _templates_upload(_monkeypatch: pytest.MonkeyPatch, path: str, content: str) -> None:
    await templates_ops.upload_template(path, content)


async def _storage_upload_text(_monkeypatch: pytest.MonkeyPatch, path: str, content: str) -> None:
    await storage_ops.upload_resource(path, content_text=content)


async def _storage_upload_base64(_monkeypatch: pytest.MonkeyPatch, path: str, content: str) -> None:
    await storage_ops.upload_resource(path, content_base64=base64.b64encode(content.encode("utf-8")).decode("ascii"))


class _RestoreRefusedError(Exception):
    """The backup restore's per-row refusal, raised so every door is asserted alike."""


async def _backup_restore(monkeypatch: pytest.MonkeyPatch, path: str, content: str) -> None:
    errors = (await restore_backup(monkeypatch, {"storage": storage_rows({path: content})}))["storage"]
    if errors:
        raise _RestoreRefusedError("\n".join(errors))


_Door = Callable[[pytest.MonkeyPatch, str, str], Awaitable[None]]
_DOORS: dict[str, _Door] = {
    "templates upload": _templates_upload,
    "storage upload (text)": _storage_upload_text,
    "storage upload (base64)": _storage_upload_base64,
    "backup restore": _backup_restore,
}
_REFUSALS: dict[str, type[Exception]] = {
    "templates upload": ConflictError,
    "storage upload (text)": ConflictError,
    "storage upload (base64)": ConflictError,
    "backup restore": _RestoreRefusedError,
}


def _holders(error: ConflictError) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", error.extra["holders"])


def _stored(installed: InstalledPrograms, path: str) -> str:
    return installed.store.items[path].decode("utf-8")


@pytest.mark.parametrize("door", list(_DOORS))
async def test_bad_jq_over_a_held_program_text_is_refused_and_the_text_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms, door: str
) -> None:
    with pytest.raises(_REFUSALS[door]) as caught:
        await _DOORS[door](monkeypatch, _INPUT, _BAD_JQ)

    message = str(caught.value)
    assert f"stored text '{_INPUT}' cannot be written" in message
    assert f"state template 't' uses '{_INPUT}' at template_jq.any_due.jq; the new text fails there: template 't'" in (
        message
    )
    assert _stored(installed, _INPUT) == _GOOD_INPUT
    assert installed.bus.publish_calls == []


@pytest.mark.parametrize("door", list(_DOORS))
async def test_good_jq_over_a_held_program_text_is_written(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms, door: str
) -> None:
    await _DOORS[door](monkeypatch, _INPUT, ".ledger | length > 1")
    assert _stored(installed, _INPUT) == ".ledger | length > 1"


@pytest.mark.parametrize("door", list(_DOORS))
async def test_bad_jq_for_a_text_no_program_body_names_is_written(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms, door: str
) -> None:
    await _DOORS[door](monkeypatch, _FREE, _BAD_JQ)
    assert _stored(installed, _FREE) == _BAD_JQ


async def test_the_templates_door_refusal_names_the_template_the_site_and_the_compile_refusal(
    installed: InstalledPrograms,
) -> None:
    with pytest.raises(ConflictError) as caught:
        await templates_ops.upload_template(_INPUT, _BAD_JQ)

    assert caught.value.status == 409
    head, *holder_lines, tail = str(caught.value).split("\n")
    holder_line = "\n".join(holder_lines)
    assert head == f"stored text '{_INPUT}' cannot be written — held by:"
    assert holder_line.startswith(
        f"- state template 't' uses '{_INPUT}' at template_jq.any_due.jq; "
        "the new text fails there: template 't' template_jq 'any_due'"
    )
    assert tail == "store a text they accept"
    [holder] = _holders(caught.value)
    assert holder["kind"] == "state template"
    assert holder["name"] == "t"
    assert holder["locator"] == {"template": _INPUT, "site": "template_jq.any_due.jq"}


@pytest.mark.parametrize(
    ("path", "site", "refusal"),
    [
        (_CHECK, "declarations.check", "template 'd' declarations check is refused"),
        (_ORPHANS, "reconcile.orphans", "template 'd' reconcile orphans is refused"),
        (_INPUT_CHECK, "reconcile.input.check", "template 'd' reconcile input check is refused"),
    ],
)
async def test_the_declarations_check_and_the_reconcile_programs_judge_a_write_of_their_text(
    installed: InstalledPrograms, path: str, site: str, refusal: str
) -> None:
    await state_templates_ops.put_state_template("d", _CHECK_AND_RECONCILE_TEMPLATE)
    before = _stored(installed, path)

    with pytest.raises(ConflictError) as caught:
        await templates_ops.upload_template(path, _BAD_JQ)

    assert f"state template 'd' uses '{path}' at {site}; the new text fails there: {refusal}" in str(caught.value)
    assert _stored(installed, path) == before


@pytest.mark.parametrize("door", list(_DOORS))
async def test_bad_jq_over_a_text_a_program_body_includes_at_depth_is_refused_and_the_text_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms, door: str
) -> None:
    await state_templates_ops.put_state_template("n", _NESTED_TEMPLATE)

    with pytest.raises(_REFUSALS[door]) as caught:
        await _DOORS[door](monkeypatch, _PART_B, _BAD_JQ)

    assert (
        f"state template 'n' uses '{_PART_B}' at template_jq.any_due.jq; "
        "the new text fails there: template 'n' template_jq 'any_due'"
    ) in str(caught.value)
    assert _stored(installed, _PART_B) == _GOOD_INPUT
    assert installed.bus.publish_calls == []
    assert await tai42_app.storage.resource_manager.render_by_id(_NESTED) == _GOOD_INPUT


@pytest.mark.parametrize("door", list(_DOORS))
async def test_good_jq_over_a_text_a_program_body_includes_at_depth_is_written(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms, door: str
) -> None:
    await state_templates_ops.put_state_template("n", _NESTED_TEMPLATE)

    await _DOORS[door](monkeypatch, _PART_B, ".ledger | length > 1")

    assert _stored(installed, _PART_B) == ".ledger | length > 1"
    assert await tai42_app.storage.resource_manager.render_by_id(_NESTED) == ".ledger | length > 1"


async def test_the_include_refusal_names_the_written_text_and_the_site_of_the_body_that_reads_it(
    installed: InstalledPrograms,
) -> None:
    await state_templates_ops.put_state_template("n", _NESTED_TEMPLATE)

    with pytest.raises(ConflictError) as caught:
        await templates_ops.upload_template(_PART_B, _BAD_JQ)

    [holder] = _holders(caught.value)
    assert holder["name"] == "n"
    assert holder["locator"] == {"template": _PART_B, "site": "template_jq.any_due.jq"}


async def test_every_template_that_refuses_the_content_is_named(installed: InstalledPrograms) -> None:
    await state_templates_ops.put_state_template("u", _INPUT_TEMPLATE)

    with pytest.raises(ConflictError) as caught:
        await templates_ops.upload_template(_INPUT, _BAD_JQ)

    assert [holder["name"] for holder in _holders(caught.value)] == ["t", "u"]


async def test_new_text_that_is_not_a_renderable_template_is_refused(installed: InstalledPrograms) -> None:
    with pytest.raises(ConflictError) as caught:
        await templates_ops.upload_template(_INPUT, "{{ oops")

    assert f"references stored id '{_INPUT}', which could not be rendered" in str(caught.value)
    assert _stored(installed, _INPUT) == _GOOD_INPUT


async def test_bytes_that_are_not_utf8_over_a_held_program_text_are_refused(installed: InstalledPrograms) -> None:
    with pytest.raises(ConflictError) as caught:
        await storage_ops.upload_resource(_INPUT, content_base64=base64.b64encode(b"\xff\xfe").decode("ascii"))

    assert (
        f"state template 't' uses '{_INPUT}' at template_jq.any_due.jq; "
        "the new text fails there: the new content is not UTF-8 text"
    ) in str(caught.value)
    assert _stored(installed, _INPUT) == _GOOD_INPUT


@pytest.mark.parametrize("door", ["templates upload", "storage upload (text)", "storage upload (base64)"])
async def test_a_template_that_cannot_be_read_refuses_the_write(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms, door: str
) -> None:
    async def _down() -> list[dict[str, Any]]:
        raise ConnectionError("states store down")

    monkeypatch.setattr(installed.states_store, "list_templates", _down)

    with pytest.raises(OperationFailedError) as caught:
        await _DOORS[door](monkeypatch, _INPUT, ".ledger | length > 1")

    assert caught.value.status == 500
    assert str(caught.value) == (
        f"stored text '{_INPUT}' cannot be written: a holder could not be read (ConnectionError)"
    )
    assert _stored(installed, _INPUT) == _GOOD_INPUT


async def test_a_backup_restore_whose_template_cannot_be_read_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    async def _down() -> list[dict[str, Any]]:
        raise ConnectionError("states store down")

    monkeypatch.setattr(installed.states_store, "list_templates", _down)

    with pytest.raises(_RestoreRefusedError, match="a holder could not be read"):
        await _backup_restore(monkeypatch, _INPUT, ".ledger | length > 1")
    assert _stored(installed, _INPUT) == _GOOD_INPUT


async def test_with_the_states_feature_off_any_content_is_written(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    monkeypatch.setattr(states_db, "states_store_configured", lambda: False)

    await templates_ops.upload_template(_INPUT, _BAD_JQ)

    assert _stored(installed, _INPUT) == _BAD_JQ


_PART_X = "parts/x.jq"
_INCLUDES_PART_X = f'. # {{% include "{_PART_X}" %}}'
# The first line lands in the including body's jq comment; the second is jq code.
_BAD_SECOND_LINE = "true\n.ledger | ("
_INLINE_BODY_TEMPLATES: dict[str, dict[str, Any]] = {
    "declarations.check": {
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}, "check": {"content": _INCLUDES_PART_X}},
    },
    "template_jq.x.jq": {
        "schema": _SCHEMA,
        "template_jq": {"x": {"purpose": "input", "jq": {"content": _INCLUDES_PART_X}}},
    },
    "reconcile.orphans": {
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}},
        "reconcile": {
            "orphans": {"content": f'[] # {{% include "{_PART_X}" %}}'},
            "close": {"content": "[]"},
        },
    },
    "reconcile.input.check": {
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}},
        "reconcile": {
            "orphans": {"content": "[]"},
            "close": {"content": "[]"},
            "input": {"schema": {"type": "object"}, "check": {"content": _INCLUDES_PART_X}},
        },
    },
}


@pytest.mark.parametrize("site", list(_INLINE_BODY_TEMPLATES))
async def test_bad_jq_over_a_text_an_inline_program_body_includes_is_refused(
    installed: InstalledPrograms, site: str
) -> None:
    installed.store.items[_PART_X] = b"true"
    await state_templates_ops.put_state_template("i", _INLINE_BODY_TEMPLATES[site])

    with pytest.raises(ConflictError) as caught:
        await templates_ops.upload_template(_PART_X, _BAD_SECOND_LINE)

    assert f"state template 'i' uses '{_PART_X}' at {site}; the new text fails there" in str(caught.value)
    assert _stored(installed, _PART_X) == "true"


@pytest.mark.parametrize("site", list(_INLINE_BODY_TEMPLATES))
async def test_a_template_whose_inline_program_body_renders_to_bad_jq_is_not_saved(
    installed: InstalledPrograms, site: str
) -> None:
    installed.store.items[_PART_X] = _BAD_SECOND_LINE.encode("utf-8")

    with pytest.raises(ValidationRejectedError, match="template 'i'"):
        await state_templates_ops.put_state_template("i", _INLINE_BODY_TEMPLATES[site])

    assert await installed.service.get_template("i") is None


_RENDERED_BODIES = {
    "declarations.check": ". != null",
    "template_jq.x.jq": "(.ledger // []) | length >= 0",
    "reconcile.orphans": "[] | map(.)",
    "reconcile.input.check": ".reason != null",
}


def _inline_body_template(site: str, body: str) -> dict[str, Any]:
    """A template whose only body at ``site`` is the inline ``body``."""
    if site == "declarations.check":
        return {"schema": _SCHEMA, "declarations": {"schema": {"type": "object"}, "check": {"content": body}}}
    if site == "template_jq.x.jq":
        return {"schema": _SCHEMA, "template_jq": {"x": {"purpose": "input", "jq": {"content": body}}}}
    reconcile: dict[str, Any] = {"orphans": {"content": "[]"}, "close": {"content": "[]"}}
    if site == "reconcile.input.check":
        reconcile["input"] = {"schema": {"type": "object"}, "check": {"content": body}}
    else:
        reconcile["orphans"] = {"content": body}
    return {"schema": _SCHEMA, "declarations": {"schema": {"type": "object"}}, "reconcile": reconcile}


@pytest.mark.parametrize("site", list(_RENDERED_BODIES))
async def test_a_template_whose_inline_body_uses_jinja_control_and_renders_to_valid_jq_is_saved(
    installed: InstalledPrograms, site: str
) -> None:
    body = f"{{% if true %}}{_RENDERED_BODIES[site]}{{% else %}}.ledger | ({{% endif %}}"

    await state_templates_ops.put_state_template("i", _inline_body_template(site, body))

    assert await installed.service.get_template("i") is not None


@pytest.mark.parametrize("site", list(_RENDERED_BODIES))
async def test_the_template_save_compiles_each_inline_body_once(
    installed: InstalledPrograms, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    compiled: list[str] = []

    class _CountingPool:
        async def run(self, fn: Any, /, *args: Any, timeout: float | None = None) -> Any:
            if fn is compile_job:
                compiled.append(args[1].expression)
            return await compute_pool().run(fn, *args, timeout=timeout)

    monkeypatch.setattr(jq_util, "compute_pool", _CountingPool)
    body = _RENDERED_BODIES[site]

    await state_templates_ops.put_state_template("i", _inline_body_template(site, body))

    assert compiled.count(body) == 1
