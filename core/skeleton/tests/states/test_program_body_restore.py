"""A backup restore whose stored texts, jq library and state templates agree restores whole.

The backup's state templates take the place of the stored ones of the same name, the library its archived files make
takes the place of the stored library, and the texts it writes take the place of the stored ones. Under ``skip``
what the target holds stays, and only what it lacks is added.
"""

from __future__ import annotations

from typing import Any

import pytest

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
_OWN = "programs/own.jq"
_NEW = "programs/new.jq"
_GOOD = "(.ledger // []) | length > 0"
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


@pytest.fixture(autouse=True)
def _one_principal_and_no_library(ownership_gate_off: None) -> None:
    """The deployment's own principal owns every record; the library is the stored files'."""


@pytest.fixture
async def installed(monkeypatch: pytest.MonkeyPatch) -> InstalledPrograms:
    """``r`` (sibling ``pending``, its ``report`` text calls ``tjq_pending``); ``t``'s file.

    ``t`` reads ``_OWN``, which calls ``t_old``, the def of ``t``'s own jq file.
    """
    programs = install_stored_programs(monkeypatch, {_REPORT: "tjq_pending({})", _OWN: "t_old > 0"})
    await state_templates_ops.put_state_template("r", _report_template("pending"))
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
            **template_sections(
                ({"name": "r", **_report_template("due")}, None),
                programs={"r": {"due": _GOOD, "report": "tjq_due({})"}},
            ),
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
            **template_sections((_by_id_template("t", _OWN), "def t_new: 1;"), programs={"t": {"uses": "t_new > 0"}}),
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
            **template_sections(
                (_by_id_template("t", _OWN), None),
                files={"shared.jq": "def shared_one: 1;"},
                programs={"t": {"uses": "shared_one > 0"}},
            ),
        },
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _OWN) == "shared_one > 0"
    assert _stored(installed, "jq-library/files/shared.jq") == "def shared_one: 1;"


async def test_the_skip_mode_keeps_the_stored_text_and_the_stored_template(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_REPORT: "tjq_due({})"}),
            **template_sections(
                ({"name": "r", **_report_template("due")}, None),
                programs={"r": {"due": _GOOD, "report": "tjq_due({})"}},
            ),
        },
        mode="skip",
    )

    # The stored text and the stored template stay (skip): nothing changes.
    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _REPORT) == "tjq_pending({})"
    kept = await installed.service.get_template("r")
    assert kept is not None
    assert set(kept.template_jq or {}) == {"pending", "report"}


async def test_under_skip_a_template_the_restore_adds_brings_its_text_and_its_jq_file(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_NEW: "n_one > 0"}),
            **template_sections((_by_id_template("n", _NEW), "def n_one: 1;"), programs={"n": {"uses": "n_one > 0"}}),
        },
        mode="skip",
    )

    assert errors == {"storage": [], "jq_library": [], "states": []}
    assert _stored(installed, _NEW) == "n_one > 0"
    assert _stored(installed, "jq-library/state-templates/n.jq") == "def n_one: 1;"
