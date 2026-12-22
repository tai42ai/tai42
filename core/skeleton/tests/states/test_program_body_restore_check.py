"""A backup restore judges each stored text it writes on the state templates and the jq library the restore leaves.

A restore is one change: the backup's state templates (the ``states`` section's) take the place of stored ones of
the same name, the library its archived files make (the ``jq_library`` section's) takes the place of the stored
library, and the texts it writes take the place of the stored ones. Each restored text is compiled into the program
bodies of the templates as they will stand after the restore, under that library, so a backup whose texts,
templates and library agree restores whole. A text that is broken for the backup's own templates is still
refused. Under ``skip`` a template the target holds stays, so it judges as stored, and only the files and
templates the target lacks join the library.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.template import TemplateEviction
from tai42_kit.settings import NotConfiguredError
from tai42_kit.utils.data.jq_library import bind_library_provider

from tai42_skeleton.app import instance
from tai42_skeleton.backup.registry import import_mode, restoring
from tai42_skeleton.backup.storage_section import _import_storage
from tai42_skeleton.operations import state_templates as state_templates_ops

from .._fakes.stored_programs import (
    InstalledPrograms,
    install_stored_programs,
    restore_backup,
    storage_rows,
    template_sections,
)

pytestmark = pytest.mark.usefixtures("admin_caller")

_REPORT = "programs/report.jq"
_HELD = "programs/held.jq"
_OWN = "programs/own.jq"
_NEW = "programs/new.jq"
_GOOD = "(.ledger // []) | length > 0"
_BAD_JQ = ".ledger | ("
_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}


def _report_template(sibling: str) -> dict[str, Any]:
    """Template ``r``: an inline input program ``sibling``, and the by-id input ``report`` that may call it."""
    return {
        "schema": _SCHEMA,
        "template_jq": {
            sibling: {"purpose": "input", "jq": {"content": _GOOD}},
            "report": {"purpose": "input", "jq": {"id": _REPORT}},
        },
    }


def _by_id_template(name: str, text_id: str) -> dict[str, Any]:
    """Template ``name`` whose one input program is the stored text ``text_id``."""
    return {"name": name, "schema": _SCHEMA, "template_jq": {"uses": {"purpose": "input", "jq": {"id": text_id}}}}


@pytest.fixture
async def installed(monkeypatch: pytest.MonkeyPatch) -> InstalledPrograms:
    """``r`` (sibling ``pending``, its ``report`` text calls ``tjq_pending``); ``h`` reads ``_HELD``; ``t``'s file.

    ``t`` reads ``_OWN``, which calls ``t_old``, the def of ``t``'s own jq file.
    """
    programs = install_stored_programs(monkeypatch, {_REPORT: "tjq_pending({})", _HELD: _GOOD, _OWN: "t_old > 0"})
    await state_templates_ops.put_state_template("r", _report_template("pending"))
    await state_templates_ops.put_state_template(
        "h", {"schema": _SCHEMA, "template_jq": {"held": {"purpose": "input", "jq": {"id": _HELD}}}}
    )
    await state_templates_ops.put_state_template("t", _by_id_template("t", _OWN), jq="def t_old: 1;")
    return programs


def _stored(installed: InstalledPrograms, path: str) -> str:
    item = installed.store.items[path]
    return item.decode("utf-8") if isinstance(item, bytes) else item


async def test_a_backup_whose_texts_and_templates_agree_restores_whole(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_REPORT: "tjq_due({})"}),
            **template_sections(({"name": "r", **_report_template("due")}, None)),
        },
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _REPORT) == "tjq_due({})"
    restored = await installed.service.get_template("r")
    assert restored is not None
    assert set(restored.template_jq or {}) == {"due", "report"}


async def test_a_restored_text_calling_a_def_of_its_templates_archived_jq_file_restores_whole(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_OWN: "t_new > 0"}),
            **template_sections((_by_id_template("t", _OWN), "def t_new: 1;")),
        },
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _OWN) == "t_new > 0"
    assert _stored(installed, "jq-library/state-templates/t.jq") == "def t_new: 1;"


async def test_a_restored_text_calling_a_def_of_an_archived_library_file_restores_whole(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_OWN: "shared_one > 0"}),
            **template_sections((_by_id_template("t", _OWN), None), files={"shared.jq": "def shared_one: 1;"}),
        },
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _OWN) == "shared_one > 0"
    assert _stored(installed, "jq-library/files/shared.jq") == "def shared_one: 1;"


async def test_a_restored_text_broken_for_the_backups_own_templates_is_refused(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_REPORT: "tjq_missing({})"}),
            **template_sections(({"name": "r", **_report_template("due")}, None)),
        },
    )

    assert len(errors["storage"]) == 1
    assert (
        f"state template 'r' uses '{_REPORT}' at template_jq.report.jq; the new text fails there"
        in (errors["storage"][0])
    )
    assert _stored(installed, _REPORT) == "tjq_pending({})"


async def test_a_live_template_the_restore_keeps_still_judges_a_restored_text(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_HELD: _BAD_JQ}),
            **template_sections(({"name": "r", **_report_template("pending")}, None)),
        },
    )

    assert len(errors["storage"]) == 1
    assert f"state template 'h' uses '{_HELD}' at template_jq.held.jq" in errors["storage"][0]
    assert _stored(installed, _HELD) == _GOOD


async def test_a_live_template_the_backup_replaces_no_longer_judges_a_text_it_stops_reading(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    held = {"name": "h", "schema": _SCHEMA, "template_jq": {"held": {"purpose": "input", "jq": {"content": _GOOD}}}}
    errors = await restore_backup(
        monkeypatch,
        {"storage": storage_rows({_HELD: _BAD_JQ}), **template_sections((held, None))},
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _HELD) == _BAD_JQ


async def test_a_text_the_skip_mode_keeps_is_judged_as_stored(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_REPORT: "tjq_due({})"}),
            **template_sections(({"name": "r", **_report_template("due")}, None)),
        },
        mode="skip",
    )

    # The stored text and the stored template stay (skip): nothing changes.
    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _REPORT) == "tjq_pending({})"
    kept = await installed.service.get_template("r")
    assert kept is not None
    assert set(kept.template_jq or {}) == {"pending", "report"}


async def test_under_skip_a_template_the_restore_adds_judges_a_restored_text_under_its_archived_jq_file(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_NEW: "n_one > 0"}),
            **template_sections((_by_id_template("n", _NEW), "def n_one: 1;")),
        },
        mode="skip",
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _NEW) == "n_one > 0"
    assert _stored(installed, "jq-library/state-templates/n.jq") == "def n_one: 1;"


async def test_under_skip_a_restored_text_broken_for_a_template_the_restore_adds_is_refused(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_NEW: "n_missing > 0"}),
            **template_sections((_by_id_template("n", _NEW), "def n_one: 1;")),
        },
        mode="skip",
    )

    assert len(errors["storage"]) == 1
    assert f"state template 'n' uses '{_NEW}' at template_jq.uses.jq; the new text fails there" in errors["storage"][0]
    assert _NEW not in installed.store.items


async def test_under_skip_a_template_the_target_keeps_does_not_judge_with_its_archived_body(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    # The archived ``t`` reads ``_NEW`` and brings ``t_new``; skip keeps the stored ``t``, which reads neither.
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_NEW: "t_new > 0"}),
            **template_sections((_by_id_template("t", _NEW), "def t_new: 1;")),
        },
        mode="skip",
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _NEW) == "t_new > 0"
    assert _stored(installed, "jq-library/state-templates/t.jq") == "def t_old: 1;"


async def test_a_unit_whose_library_refuses_leaves_the_stored_templates_judging(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_OWN: "t_new > 0"}),
            **template_sections((_by_id_template("t", _OWN), "def t_new: 1;"), files={"bad.jq": "def ("}),
        },
    )

    assert len(errors["storage"]) == 1
    assert f"state template 't' uses '{_OWN}' at template_jq.uses.jq; the new text fails there" in errors["storage"][0]
    assert len(errors["jq_library"]) == 1
    assert _stored(installed, _OWN) == "t_old > 0"
    assert _stored(installed, "jq-library/state-templates/t.jq") == "def t_old: 1;"


async def test_a_restored_text_broken_for_a_template_whose_inline_check_calls_a_def_of_its_archived_jq_file_is_refused(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    template = {
        "name": "n",
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}, "check": {"content": "n_one > 0"}},
        "template_jq": {"uses": {"purpose": "input", "jq": {"id": _NEW}}},
    }
    errors = await restore_backup(
        monkeypatch,
        {"storage": storage_rows({_NEW: _BAD_JQ}), **template_sections((template, "def n_one: 1;"))},
    )

    assert len(errors["storage"]) == 1
    assert f"state template 'n' uses '{_NEW}' at template_jq.uses.jq; the new text fails there" in errors["storage"][0]
    assert _NEW not in installed.store.items


async def test_a_restored_text_a_file_of_a_refused_library_unit_includes_restores(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({"b/x": "1"}),
            **template_sections(files={"bad.jq": "def broken: (;", "base.jq": 'def base: {% include "b/x" %};'}),
        },
    )

    assert errors["storage"] == []
    assert len(errors["jq_library"]) == 1
    assert "jq-library/files/bad.jq" in errors["jq_library"][0]
    assert _stored(installed, "b/x") == "1"
    assert "jq-library/files/base.jq" not in installed.store.items


async def test_during_a_states_restore_a_store_fault_of_a_restored_row_s_write_propagates_as_itself(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    rows = storage_rows({_NEW: _GOOD})
    checked = {
        "name": "c",
        "schema": _SCHEMA,
        "declarations": {"schema": {"type": "object"}, "check": {"content": "c_one > 0"}},
    }
    states = template_sections((checked, None))["states"]

    async def unset(_directory: str | None = None) -> list[str]:
        raise NotConfiguredError("storage is not configured")

    monkeypatch.setattr(installed.store, "list", unset)
    instance.app._fire_template_evicted(TemplateEviction(path="jq-library", prefix=True))
    replaced = bind_library_provider(instance.app._jq_library)
    try:
        with (
            import_mode("overwrite"),
            restoring({"storage": rows, "states": states}),
            pytest.raises(NotConfiguredError, match=r"^storage is not configured$"),
        ):
            await _import_storage(rows)
    finally:
        bind_library_provider(replaced)
