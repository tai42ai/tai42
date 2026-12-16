"""A backup restore judges each stored text it writes on the state templates the restore leaves.

A restore is one change: the backup's state templates take the place of live ones of the same name,
and the texts it writes take the place of the stored ones. Each restored text is compiled into
the program bodies of the templates as they will stand after the restore, so a backup whose texts
and templates agree restores whole. A text that is broken for the backup's own templates is
still refused.
"""

from __future__ import annotations

import pytest

from tai42_skeleton.operations import states as states_ops

from .._fakes.stored_programs import (
    InstalledPrograms,
    install_stored_programs,
    restore_backup,
    states_payload,
    storage_rows,
)

pytestmark = pytest.mark.usefixtures("admin_caller")

_REPORT = "programs/report.jq"
_HELD = "programs/held.jq"
_GOOD = "(.ledger // []) | length > 0"
_BAD_JQ = ".ledger | ("
_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}


def _report_template(sibling: str) -> dict:
    """Template ``r``: an inline input program ``sibling``, and the by-id input ``report`` that may call it."""
    return {
        "schema": _SCHEMA,
        "template_jq": {
            sibling: {"purpose": "input", "jq": {"content": _GOOD}},
            "report": {"purpose": "input", "jq": {"id": _REPORT}},
        },
    }


@pytest.fixture
async def installed(monkeypatch: pytest.MonkeyPatch) -> InstalledPrograms:
    """Template ``r`` with sibling ``pending``, whose ``report`` text calls ``tjq_pending``; ``h`` reads ``_HELD``."""
    programs = install_stored_programs(monkeypatch, {_REPORT: "tjq_pending({})", _HELD: _GOOD})
    await states_ops.put_state_template("r", _report_template("pending"))
    await states_ops.put_state_template(
        "h", {"schema": _SCHEMA, "template_jq": {"held": {"purpose": "input", "jq": {"id": _HELD}}}}
    )
    return programs


def _stored(installed: InstalledPrograms, path: str) -> str:
    return installed.store.items[path].decode("utf-8")


async def test_a_backup_whose_texts_and_templates_agree_restores_whole(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_REPORT: "tjq_due({})"}),
            "states": states_payload([{"name": "r", **_report_template("due")}]),
        },
    )

    assert errors == {"storage": [], "states": []}
    assert _stored(installed, _REPORT) == "tjq_due({})"
    restored = await installed.service.get_template("r")
    assert restored is not None
    assert set(restored.template_jq or {}) == {"due", "report"}


async def test_a_restored_text_broken_for_the_backups_own_templates_is_refused(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_REPORT: "tjq_missing({})"}),
            "states": states_payload([{"name": "r", **_report_template("due")}]),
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
            "states": states_payload([{"name": "r", **_report_template("pending")}]),
        },
    )

    assert len(errors["storage"]) == 1
    assert f"state template 'h' uses '{_HELD}' at template_jq.held.jq" in errors["storage"][0]
    assert _stored(installed, _HELD) == _GOOD


async def test_a_live_template_the_backup_replaces_no_longer_judges_a_text_it_stops_reading(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_HELD: _BAD_JQ}),
            "states": states_payload(
                [
                    {
                        "name": "h",
                        "schema": _SCHEMA,
                        "template_jq": {"held": {"purpose": "input", "jq": {"content": _GOOD}}},
                    }
                ]
            ),
        },
    )

    assert errors == {"storage": [], "states": []}
    assert _stored(installed, _HELD) == _BAD_JQ


async def test_a_text_the_skip_mode_keeps_is_judged_as_stored(
    monkeypatch: pytest.MonkeyPatch, installed: InstalledPrograms
) -> None:
    errors = await restore_backup(
        monkeypatch,
        {
            "storage": storage_rows({_REPORT: "tjq_due({})"}),
            "states": states_payload([{"name": "r", **_report_template("due")}]),
        },
        mode="skip",
    )

    # The stored text stays (skip), so the backup's template, whose sibling is ``due``, cannot use it.
    assert errors["storage"] == []
    assert _stored(installed, _REPORT) == "tjq_pending({})"
    assert len(errors["states"]) == 1
    assert "template 'r'" in errors["states"][0]
