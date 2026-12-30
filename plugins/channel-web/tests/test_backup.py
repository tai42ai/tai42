"""The ``channel_web_words``, ``channel_web_gates`` and ``channel_web_settings`` backup sections: export every
identity's record, import it back, refuse a document that is not an archive, and idempotent registration."""

from __future__ import annotations

import hashlib
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.backup import BackupSectionReport
from tai42_kit.backup.import_mode import bound_import_mode
from tai42_kit.backup.payload import BackupPayloadVersionError
from tai42_kit.backup.report import keeping_report

from tai42_channel_web import backup
from tai42_channel_web.backup import (
    ArchiveError,
    export_gates,
    export_settings,
    export_words,
    import_gates,
    import_settings,
    import_words,
)
from tai42_channel_web.store.chat_settings import WebChatSettings, get_chat_settings, set_chat_settings
from tai42_channel_web.store.entry_gate import (
    RouteGate,
    check_entry_code,
    is_gate_enabled,
    list_entry_codes,
    list_gates,
    mint_entry_code,
    set_gate,
)
from tai42_channel_web.store.words import get_words, set_words
from tai42_channel_web.words import WebWords

from .conftest import IDENTITY, OTHER_IDENTITY, FakeRedis

_ONE = {"transport": {"busy": "Hold on a moment."}}
_TWO = {"page": {"not_a_navigation": {"heading": "Open the link", "text": "Open the chat link directly."}}}


async def test_export_carries_every_identity_words(web_env, fake_redis: FakeRedis):
    await set_words(IDENTITY, WebWords.model_validate(_ONE))
    await set_words(OTHER_IDENTITY, WebWords.model_validate(_TWO))
    assert await export_words() == {"version": 1, "words": {IDENTITY: _ONE, OTHER_IDENTITY: _TWO}}


async def test_export_is_empty_when_the_store_is_off(no_web_env):
    assert await export_words() == {"version": 1, "words": {}}


async def test_an_overwriting_import_replaces_the_words_set_and_adds_the_rest(web_env, fake_redis: FakeRedis):
    await set_words(IDENTITY, WebWords.model_validate(_TWO))
    with bound_import_mode("overwrite"):
        report = await import_words({"version": 1, "words": {IDENTITY: _ONE, OTHER_IDENTITY: _TWO}})
    assert await get_words(IDENTITY) == WebWords.model_validate(_ONE)
    assert await get_words(OTHER_IDENTITY) == WebWords.model_validate(_TWO)
    assert report == BackupSectionReport(created=1, updated=1, details={"skipped_existing": 0})


async def test_a_skipping_import_leaves_the_words_set_and_adds_the_rest(web_env, fake_redis: FakeRedis):
    await set_words(IDENTITY, WebWords.model_validate(_TWO))
    with bound_import_mode("skip"):
        report = await import_words({"version": 1, "words": {IDENTITY: _ONE, OTHER_IDENTITY: _TWO}})
    assert await get_words(IDENTITY) == WebWords.model_validate(_TWO)
    assert await get_words(OTHER_IDENTITY) == WebWords.model_validate(_TWO)
    assert report == BackupSectionReport(created=1, details={"skipped_existing": 1})


async def test_an_import_that_fails_part_way_keeps_the_count_of_the_words_it_stored(
    web_env, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    async def _set_words(identity: str, words: WebWords) -> None:
        if identity == OTHER_IDENTITY:
            raise ConnectionError("the store is down")
        await set_words(identity, words)

    monkeypatch.setattr(backup, "set_words", _set_words)
    with keeping_report() as kept:
        with pytest.raises(ConnectionError, match="the store is down"):
            await import_words({"version": 1, "words": {IDENTITY: _ONE, OTHER_IDENTITY: _TWO}})
        assert kept.report == BackupSectionReport(created=1, details={"skipped_existing": 0})
    assert await get_words(IDENTITY) == WebWords.model_validate(_ONE)


async def test_an_export_imports_back_unchanged(web_env, fake_redis: FakeRedis):
    await set_words(IDENTITY, WebWords.model_validate(_ONE))
    document = await export_words()
    fake_redis.store.clear()
    await import_words(document)
    assert await export_words() == document


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 1, "words": {IDENTITY: {"transport": {"busy": " "}}}},
        {"version": 1, "words": {IDENTITY: {"transport": {"no_such_sentence": "x"}}}},
        {"version": 1, "words": {IDENTITY: {}}},
        {"version": 1, "words": {IDENTITY: {"page": {"link_invalid": {}}}}},
        {"version": 1, "words": {"site:alpha": _ONE}},
        {"version": 1, "words": ["not", "a", "map"]},
        {"version": 1},
        ["not", "a", "document"],
    ],
)
async def test_a_document_that_is_not_a_valid_archive_is_refused_before_any_write(
    web_env, fake_redis: FakeRedis, payload
):
    # A valid entry beside the broken one is not written either: the whole document is refused.
    if isinstance(payload, dict) and isinstance(payload.get("words"), dict):
        payload = {**payload, "words": {OTHER_IDENTITY: _TWO, **payload["words"]}}
    with pytest.raises(ArchiveError):
        await import_words(payload)
    assert fake_redis.store == {}


async def test_a_refused_words_entry_names_the_field_never_the_value(web_env, fake_redis: FakeRedis):
    with pytest.raises(ArchiveError) as refused:
        await import_words({"version": 1, "words": {IDENTITY: {"page": {"secret-key": "secret-value"}}}})
    assert str(refused.value).endswith("are not valid: page: Extra inputs are not permitted")
    assert "secret" not in str(refused.value)
    assert await get_words(IDENTITY) is None


@pytest.mark.parametrize("version", [2, True, None])
async def test_a_document_of_a_version_this_plugin_does_not_read_is_refused_before_any_write(
    web_env, fake_redis: FakeRedis, version
):
    payload = (
        {"words": {OTHER_IDENTITY: _TWO}} if version is None else {"version": version, "words": {OTHER_IDENTITY: _TWO}}
    )
    with pytest.raises(BackupPayloadVersionError):
        await import_words(payload)
    assert fake_redis.store == {}


async def test_import_with_words_refuses_when_the_store_is_off(no_web_env):
    with pytest.raises(RuntimeError, match="store is not configured"):
        await import_words({"version": 1, "words": {IDENTITY: _ONE}})


async def test_an_empty_import_with_the_store_off_writes_nothing(no_web_env):
    report = await import_words({"version": 1, "words": {}})
    assert (report.created, report.updated) == (0, 0)


def _code(raw: str, *, expires_at: datetime | None = None, label: str | None = None) -> dict[str, Any]:
    """One archived entry code: the record of the raw code ``raw``."""
    return {
        "code_id": hashlib.sha256(raw.encode()).hexdigest(),
        "label": label,
        "created_at": "2026-01-01T00:00:00+00:00",
        "expires_at": None if expires_at is None else expires_at.isoformat(),
    }


def _gates(**gates: dict[str, Any]) -> dict[str, Any]:
    """A gates document of ``first`` (:data:`IDENTITY`) and ``second`` (:data:`OTHER_IDENTITY`)."""
    names = {"first": IDENTITY, "second": OTHER_IDENTITY}
    return {"version": 1, "gates": {names[key]: gate for key, gate in gates.items()}}


async def test_a_gated_route_comes_back_gated_with_its_codes(web_env, fake_redis: FakeRedis):
    await set_gate(IDENTITY, True)
    lasting, _ = await mint_entry_code(IDENTITY, "launch", None)
    ending, ending_id = await mint_entry_code(IDENTITY, None, datetime.now(UTC) + timedelta(hours=1))
    document = await export_gates()
    fake_redis.store.clear()
    fake_redis.ttls.clear()

    report = await import_gates(document)

    assert report == BackupSectionReport(created=1, details={"skipped_existing": 0, "expired": 0})
    assert await is_gate_enabled(IDENTITY) is True
    assert await check_entry_code(IDENTITY, lasting) is True
    assert await check_entry_code(IDENTITY, ending) is True
    # The restored code ends when it did: its lifetime is what its expiry leaves.
    ttls = {key: ttl for key, ttl in fake_redis.ttls.items() if key in fake_redis.store}
    assert list(ttls) == [f"channel:web:entry_code:{IDENTITY}:{ending_id}"]
    assert 3500 <= ttls[f"channel:web:entry_code:{IDENTITY}:{ending_id}"] <= 3600
    assert await export_gates() == document


async def test_the_gates_export_carries_each_route_with_the_flag_or_a_code(web_env, fake_redis: FakeRedis):
    await set_gate(IDENTITY, True)
    _, code_id = await mint_entry_code(OTHER_IDENTITY, "early", None)
    [code] = await list_entry_codes(OTHER_IDENTITY)
    assert await export_gates() == {
        "version": 1,
        "gates": {
            IDENTITY: {"enabled": True, "codes": []},
            OTHER_IDENTITY: {
                "enabled": False,
                "codes": [{"code_id": code_id, "label": "early", "created_at": code.created_at, "expires_at": None}],
            },
        },
    }


async def test_the_gates_export_is_empty_when_the_store_is_off(no_web_env):
    assert await export_gates() == {"version": 1, "gates": {}}


async def test_an_expired_code_is_counted_and_not_written(web_env, fake_redis: FakeRedis):
    past = datetime.now(UTC) - timedelta(minutes=1)
    report = await import_gates(
        _gates(first={"enabled": True, "codes": [_code("old", expires_at=past), _code("live")]})
    )
    assert report == BackupSectionReport(created=1, details={"skipped_existing": 0, "expired": 1})
    assert await is_gate_enabled(IDENTITY) is True
    assert await check_entry_code(IDENTITY, "old") is False
    assert await check_entry_code(IDENTITY, "live") is True


async def test_a_skipping_import_leaves_a_gate_that_is_set(web_env, fake_redis: FakeRedis):
    # One route has its flag alone, the other a code alone: either is a gate already set.
    await set_gate(IDENTITY, True)
    kept, _ = await mint_entry_code(OTHER_IDENTITY, None, None)
    before = dict(fake_redis.store)
    archived = {"enabled": True, "codes": [_code("archived")]}
    with bound_import_mode("skip"):
        report = await import_gates(_gates(first=archived, second=archived))
    assert report == BackupSectionReport(details={"skipped_existing": 2, "expired": 0})
    assert fake_redis.store == before
    assert await check_entry_code(OTHER_IDENTITY, kept) is True


async def test_an_overwriting_import_replaces_the_flag_and_the_codes(web_env, fake_redis: FakeRedis):
    await set_gate(IDENTITY, True)
    replaced, _ = await mint_entry_code(IDENTITY, None, None)
    with bound_import_mode("overwrite"):
        report = await import_gates(
            _gates(
                first={"enabled": False, "codes": [_code("archived")]},
                second={"enabled": True, "codes": []},
            )
        )
    assert report == BackupSectionReport(created=1, updated=1, details={"skipped_existing": 0, "expired": 0})
    assert await is_gate_enabled(IDENTITY) is False
    assert await check_entry_code(IDENTITY, replaced) is False
    assert await check_entry_code(IDENTITY, "archived") is True
    assert await is_gate_enabled(OTHER_IDENTITY) is True


async def test_a_gate_whose_write_fails_stays_as_it_was(
    web_env, fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    await set_gate(IDENTITY, True)
    kept, _ = await mint_entry_code(IDENTITY, None, None)
    before = dict(fake_redis.store)

    async def lost(*args: object, **kwargs: object) -> bool:
        raise ConnectionError("connection lost")

    monkeypatch.setattr(fake_redis, "set", lost)
    with bound_import_mode("overwrite"), pytest.raises(ConnectionError, match="connection lost"):
        await import_gates(_gates(first={"enabled": True, "codes": [_code("archived")]}))
    assert fake_redis.store == before
    assert await check_entry_code(IDENTITY, kept) is True


_GATE = {"enabled": True, "codes": []}


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 1, "gates": {IDENTITY: {"enabled": "yes", "codes": []}}},
        {"version": 1, "gates": {IDENTITY: {"codes": []}}},
        {"version": 1, "gates": {IDENTITY: {"enabled": True}}},
        {"version": 1, "gates": {IDENTITY: {**_GATE, "no_such_field": 1}}},
        {"version": 1, "gates": {IDENTITY: {"enabled": True, "codes": [{**_code("x"), "code_id": "not-a-hash"}]}}},
        {"version": 1, "gates": {IDENTITY: {"enabled": True, "codes": [{**_code("x"), "expires_at": "soon"}]}}},
        {
            "version": 1,
            "gates": {IDENTITY: {"enabled": True, "codes": [{**_code("x"), "expires_at": "2099-01-01T00:00:00"}]}},
        },
        {"version": 1, "gates": {"site:alpha": _GATE}},
        {"version": 1, "gates": ["not", "a", "map"]},
        {"version": 1},
        ["not", "a", "document"],
    ],
)
async def test_a_document_that_is_not_a_valid_gates_archive_writes_nothing(web_env, fake_redis: FakeRedis, payload):
    if isinstance(payload, dict) and isinstance(payload.get("gates"), dict):
        payload = {**payload, "gates": {OTHER_IDENTITY: _GATE, **payload["gates"]}}
    with pytest.raises(ArchiveError):
        await import_gates(payload)
    assert fake_redis.store == {}


async def test_a_gates_document_of_another_version_writes_nothing(web_env, fake_redis: FakeRedis):
    with pytest.raises(BackupPayloadVersionError):
        await import_gates({"version": 2, "gates": {IDENTITY: _GATE}})
    assert fake_redis.store == {}


async def test_import_with_gates_refuses_when_the_store_is_off(no_web_env):
    with pytest.raises(RuntimeError, match="store is not configured"):
        await import_gates({"version": 1, "gates": {IDENTITY: _GATE}})


async def test_the_gates_listing_reads_each_identity_verbatim(web_env, fake_redis: FakeRedis):
    await set_gate("*", True)
    await mint_entry_code("*", None, None)
    await mint_entry_code("a/b", None, None)
    assert await list_gates() == {
        "*": RouteGate(enabled=True, codes=await list_entry_codes("*")),
        "a/b": RouteGate(enabled=False, codes=await list_entry_codes("a/b")),
    }


_TITLED: dict[str, Any] = {"page_title": "Assistant", "session_ttl_seconds": 7200}
_RETRIES: dict[str, Any] = {"max_answer_retries": 2, "media": {"max_image_bytes": 5}}


async def test_the_settings_export_carries_each_route_s_set_members_and_imports_back(web_env, fake_redis: FakeRedis):
    await set_chat_settings(IDENTITY, WebChatSettings.model_validate(_TITLED))
    await set_chat_settings(OTHER_IDENTITY, WebChatSettings.model_validate(_RETRIES))
    document = await export_settings()
    assert document == {"version": 1, "settings": {IDENTITY: _TITLED, OTHER_IDENTITY: _RETRIES}}
    fake_redis.store.clear()
    assert await import_settings(document) == BackupSectionReport(created=2, details={"skipped_existing": 0})
    assert await export_settings() == document


async def test_the_settings_export_is_empty_when_the_store_is_off(no_web_env):
    assert await export_settings() == {"version": 1, "settings": {}}


@pytest.mark.parametrize(
    ("mode", "kept", "counts"),
    [
        ("skip", _RETRIES, {"created": 1, "details": {"skipped_existing": 1}}),
        ("overwrite", _TITLED, {"created": 1, "updated": 1, "details": {"skipped_existing": 0}}),
    ],
)
async def test_a_settings_import_leaves_or_replaces_the_settings_set_as_the_mode_says(
    web_env, fake_redis: FakeRedis, mode, kept, counts
):
    await set_chat_settings(IDENTITY, WebChatSettings.model_validate(_RETRIES))
    with bound_import_mode(mode):
        report = await import_settings({"version": 1, "settings": {IDENTITY: _TITLED, OTHER_IDENTITY: _TITLED}})
    assert report == BackupSectionReport(**counts)
    assert await get_chat_settings(IDENTITY) == WebChatSettings.model_validate(kept)
    assert await get_chat_settings(OTHER_IDENTITY) == WebChatSettings.model_validate(_TITLED)


@pytest.mark.parametrize(
    "entry", [{}, {"page_title": None}, {"max_answer_retries": 0}, {"keepalive_seconds": 5}, ["not", "a", "record"]]
)
async def test_a_settings_document_with_an_invalid_entry_writes_nothing(web_env, fake_redis: FakeRedis, entry):
    with pytest.raises(ArchiveError, match=IDENTITY):
        await import_settings({"version": 1, "settings": {OTHER_IDENTITY: _TITLED, IDENTITY: entry}})
    assert fake_redis.store == {}


async def test_a_settings_document_with_media_lists_a_rule_refuses_writes_nothing(web_env, fake_redis: FakeRedis):
    entry = {"media": {"document_none_sniff_mime_allowlist": ["text/markdown"]}}
    with pytest.raises(ArchiveError, match=rf"{IDENTITY}.*entries must be on the document allowlist"):
        await import_settings({"version": 1, "settings": {OTHER_IDENTITY: _TITLED, IDENTITY: entry}})
    assert fake_redis.store == {}


async def test_import_with_settings_refuses_when_the_store_is_off(no_web_env):
    with pytest.raises(RuntimeError, match="channel_web_settings"):
        await import_settings({"version": 1, "settings": {IDENTITY: _TITLED}})


def test_the_sections_register_once_and_not_as_secrets(stub_app, monkeypatch):
    class _Backup:
        def __init__(self) -> None:
            self.registered: list[tuple] = []

        def sections(self):
            return [types.SimpleNamespace(name=name) for (name, *_rest) in self.registered]

        def register_section(self, name, exporter, importer, *, secret=False):
            self.registered.append((name, exporter, importer, secret))

    fake = _Backup()
    monkeypatch.setattr(stub_app, "backup", fake, raising=False)
    backup.register_backup_sections()
    assert fake.registered == [
        ("channel_web_words", export_words, import_words, False),
        ("channel_web_gates", export_gates, import_gates, False),
        ("channel_web_settings", export_settings, import_settings, False),
    ]
    backup.register_backup_sections()
    assert len(fake.registered) == 3


def test_the_routes_package_arms_the_sections_on_startup(stub_app):
    import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)

    assert backup.register_backup_sections in stub_app.lifecycle.startup_hooks
