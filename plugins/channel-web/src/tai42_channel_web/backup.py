"""The plugin's backup sections: ``channel_web_words``, ``channel_web_gates`` and ``channel_web_settings``.

Each document is ``{"version": 1, <map>: {identity: entry}}``: the words section maps every web
route's stored words, the gates section every web route's gate flag and entry codes, the settings
section every web route's own settings. An importer validates the whole document before it writes
anything, then stores each identity's entry, one already set being left or replaced as the import's
mode says. No section is secret: the words are the texts a visitor reads, a code's id is its hash,
which admits nobody, and the settings are a title, lifetimes, limits and
file types.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC
from typing import Any, Final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_kit.backup.import_mode import current_import_mode
from tai42_kit.backup.payload import read_payload_version
from tai42_kit.backup.report import section_report
from tai42_kit.interactions import media_ingest_own_checked
from tai42_kit.model_refusals import refusals_text

from tai42_channel_web.routes.dtos import _clean_identity
from tai42_channel_web.routes.session_access import _store_configured
from tai42_channel_web.store.chat_settings import (
    WebChatSettings,
    get_chat_settings,
    list_chat_settings,
    set_chat_settings,
    settings_payload,
)
from tai42_channel_web.store.entry_gate import EntryCode, RouteGate, list_gates, replace_gate
from tai42_channel_web.store.words import get_words, list_words, set_words
from tai42_channel_web.words import WebWords, stored_payload

_WORDS_SECTION: Final = "channel_web_words"
_GATES_SECTION: Final = "channel_web_gates"
_SETTINGS_SECTION: Final = "channel_web_settings"
_VERSION: Final = 1


class ArchiveError(ValueError):
    """A section's document that is not a valid archive of it; nothing is written."""


class _ArchivedCode(BaseModel):
    """One entry code of a gates document; ``code_id`` is the sha256 hex the code is stored under."""

    model_config = ConfigDict(extra="forbid")

    code_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str | None
    created_at: AwareDatetime
    expires_at: AwareDatetime | None


class _ArchivedGate(BaseModel):
    """One web route's entry of a gates document."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    codes: list[_ArchivedCode]


def _archive_entries[EntryT: BaseModel](
    payload: Any,
    *,
    section: str,
    entries_key: str,
    entry_model: type[EntryT],
    check: Callable[[EntryT], object] | None = None,
) -> dict[str, EntryT]:
    """The validated entries of a section's document by identity, or an error naming the first fault.

    ``check`` raises ``ValueError`` for an entry the model takes and this deployment does not.
    A payload whose version this plugin does not read raises the kit's
    :class:`~tai42_kit.backup.payload.BackupPayloadVersionError`; any other fault raises
    :class:`ArchiveError`.
    """
    if not isinstance(payload, dict):
        raise ArchiveError(f"the {section} backup payload is not an object")
    read_payload_version(payload, supported=_VERSION, section=section)
    archived = payload.get(entries_key)
    if not isinstance(archived, dict):
        raise ArchiveError(f"the {section} backup payload carries no {entries_key} map")
    entries: dict[str, EntryT] = {}
    for identity, entry in archived.items():
        if not isinstance(identity, str) or _clean_identity(identity) != identity:
            raise ArchiveError(f"the {section} backup payload names an unusable web route {identity!r}")
        try:
            entries[identity] = entry_model.model_validate(entry)
            if check is not None:
                check(entries[identity])
        except ValueError as exc:
            reason = refusals_text(entry_model, exc) if isinstance(exc, ValidationError) else str(exc)
            raise ArchiveError(
                f"the {section} {entries_key} for web route {identity!r} are not valid: {reason}"
            ) from exc
    return entries


def _require_store(section: str) -> None:
    """Refuse an import with entries where no store is configured: they would have nowhere to go."""
    if not _store_configured():
        raise RuntimeError(
            f"cannot import the {section} section: the web channel store is not configured on this deployment"
        )


async def _store_entries[EntryT](
    entries: dict[str, EntryT],
    report: BackupSectionReport,
    *,
    is_set: Callable[[str], Awaitable[bool]],
    store: Callable[[str, EntryT], Awaitable[None]],
) -> None:
    """Store each identity's entry, counting it in ``report``.

    Under ``skip`` an entry already set is left as it is, counted in ``details["skipped_existing"]``;
    under ``overwrite`` it is replaced. A store failure raises, the count of the entries stored before
    it kept.
    """
    overwrite = current_import_mode() == "overwrite"
    for identity, entry in entries.items():
        existed = await is_set(identity)
        if existed and not overwrite:
            report.details["skipped_existing"] += 1
            continue
        await store(identity, entry)
        if existed:
            report.updated += 1
        else:
            report.created += 1


async def _import_records[RecordT: BaseModel](
    payload: Any,
    *,
    section: str,
    entries_key: str,
    model: type[RecordT],
    get: Callable[[str], Awaitable[RecordT | None]],
    store: Callable[[str, RecordT], Awaitable[None]],
    check: Callable[[RecordT], object] | None = None,
) -> BackupSectionReport:
    """Import a section whose entry is the one record ``model`` an identity is stored under."""
    entries = _archive_entries(payload, section=section, entries_key=entries_key, entry_model=model, check=check)
    if not entries:
        return BackupSectionReport()
    _require_store(section)

    async def is_set(identity: str) -> bool:
        return await get(identity) is not None

    report = section_report(BackupSectionReport(details={"skipped_existing": 0}))
    await _store_entries(entries, report, is_set=is_set, store=store)
    return report


async def export_words() -> dict[str, Any]:
    """The words section's exporter: every web route's words.

    An empty map when no store is configured on this deployment (no words can exist).
    """
    listed = await list_words() if _store_configured() else {}
    return {"version": _VERSION, "words": {identity: stored_payload(words) for identity, words in listed.items()}}


async def import_words(payload: Any) -> BackupSectionReport:
    """The words section's importer: store each identity's words from ``payload``."""
    return await _import_records(
        payload, section=_WORDS_SECTION, entries_key="words", model=WebWords, get=get_words, store=set_words
    )


def _code_entry(code: EntryCode) -> dict[str, Any]:
    return {
        "code_id": code.code_id,
        "label": code.label,
        "created_at": code.created_at,
        "expires_at": code.expires_at,
    }


async def export_gates() -> dict[str, Any]:
    """The gates section's exporter: every web route with the gate flag set or a live code.

    An empty map when no store is configured on this deployment (no gate can exist).
    """
    listed = await list_gates() if _store_configured() else {}
    return {
        "version": _VERSION,
        "gates": {
            identity: {"enabled": gate.enabled, "codes": [_code_entry(code) for code in gate.codes]}
            for identity, gate in listed.items()
        },
    }


def _route_gate(archived: _ArchivedGate) -> RouteGate:
    return RouteGate(
        enabled=archived.enabled,
        codes=[
            EntryCode(
                code_id=code.code_id,
                label=code.label,
                created_at=code.created_at.astimezone(UTC).isoformat(),
                expires_at=code.expires_at.astimezone(UTC).isoformat() if code.expires_at is not None else None,
            )
            for code in archived.codes
        ],
    )


async def import_gates(payload: Any) -> BackupSectionReport:
    """The gates section's importer: store each identity's gate flag and codes from ``payload``.

    A gate is already set where its flag or any code is present; replacing it removes the codes
    present. A code past its ``expires_at`` is not written, counted in ``details["expired"]``.
    """
    archived = _archive_entries(payload, section=_GATES_SECTION, entries_key="gates", entry_model=_ArchivedGate)
    if not archived:
        return BackupSectionReport()
    _require_store(_GATES_SECTION)
    gates = {identity: _route_gate(gate) for identity, gate in archived.items()}
    present = await list_gates()
    report = section_report(BackupSectionReport(details={"skipped_existing": 0, "expired": 0}))

    async def is_set(identity: str) -> bool:
        return identity in present

    async def store(identity: str, gate: RouteGate) -> None:
        report.details["expired"] += await replace_gate(identity, gate, present.get(identity))

    await _store_entries(gates, report, is_set=is_set, store=store)
    return report


async def export_settings() -> dict[str, Any]:
    """The settings section's exporter: every web route's own settings.

    An empty map when no store is configured on this deployment (no settings can exist).
    """
    listed = await list_chat_settings() if _store_configured() else {}
    return {
        "version": _VERSION,
        "settings": {identity: settings_payload(settings) for identity, settings in listed.items()},
    }


async def import_settings(payload: Any) -> BackupSectionReport:
    """The settings section's importer: store each identity's own settings from ``payload``."""
    return await _import_records(
        payload,
        section=_SETTINGS_SECTION,
        entries_key="settings",
        model=WebChatSettings,
        get=get_chat_settings,
        store=set_chat_settings,
        check=lambda settings: media_ingest_own_checked(settings.media),
    )


@tai42_app.lifecycle.on_startup
def register_backup_sections() -> None:
    """Register the plugin's sections once per boot.

    Idempotent: the host keeps one backup registry across reloads, so a re-run skips rather than
    tripping the duplicate-name guard.
    """
    registered = {section.name for section in tai42_app.backup.sections()}
    if _WORDS_SECTION not in registered:
        tai42_app.backup.register_section(_WORDS_SECTION, export_words, import_words)
    if _GATES_SECTION not in registered:
        tai42_app.backup.register_section(_GATES_SECTION, export_gates, import_gates)
    if _SETTINGS_SECTION not in registered:
        tai42_app.backup.register_section(_SETTINGS_SECTION, export_settings, import_settings)
