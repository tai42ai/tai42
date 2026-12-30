"""``MEDIA_INGEST_*``: caps, allowlists, their rules, env override, and a thing's own values over them."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from tai42_contract.interactions.models import MediaKind

from tai42_kit.interactions import (
    MediaIngestOwn,
    MediaIngestSettings,
    media_ingest_over,
    media_ingest_own_checked,
    media_ingest_settings,
)

from ..registered_groups import registered_fields  # noqa: TID252 shared across the suite's packages


@pytest.fixture(autouse=True)
def _clear_cache():
    media_ingest_settings.cache_clear()
    yield
    media_ingest_settings.cache_clear()


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "MEDIA_INGEST_MAX_IMAGE_BYTES",
        "MEDIA_INGEST_MAX_AUDIO_BYTES",
        "MEDIA_INGEST_MAX_VIDEO_BYTES",
        "MEDIA_INGEST_MAX_DOCUMENT_BYTES",
    ):
        monkeypatch.delenv(name, raising=False)
    media_ingest_settings.cache_clear()
    settings = media_ingest_settings()

    assert settings.max_image_bytes == 8 * 1024 * 1024
    assert settings.max_audio_bytes == 16 * 1024 * 1024
    assert settings.max_video_bytes == 25 * 1024 * 1024
    assert settings.max_document_bytes == 25 * 1024 * 1024


def test_cap_for_each_kind() -> None:
    settings = MediaIngestSettings()
    assert settings.cap_for(MediaKind.IMAGE) == settings.max_image_bytes
    assert settings.cap_for(MediaKind.AUDIO) == settings.max_audio_bytes
    assert settings.cap_for(MediaKind.VIDEO) == settings.max_video_bytes
    assert settings.cap_for(MediaKind.DOCUMENT) == settings.max_document_bytes


def test_max_cap_is_the_largest() -> None:
    settings = MediaIngestSettings()
    assert settings.max_cap == max(
        settings.max_image_bytes,
        settings.max_audio_bytes,
        settings.max_video_bytes,
        settings.max_document_bytes,
    )
    assert settings.max_cap == 25 * 1024 * 1024


@pytest.mark.parametrize(
    "name",
    [
        "max_image_bytes",
        "max_audio_bytes",
        "max_video_bytes",
        "max_document_bytes",
    ],
)
def test_caps_must_be_positive(name: str) -> None:
    with pytest.raises(ValidationError):
        MediaIngestSettings.model_validate({name: 0})


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEDIA_INGEST_MAX_IMAGE_BYTES", "1234")
    media_ingest_settings.cache_clear()
    settings = media_ingest_settings()
    assert settings.max_image_bytes == 1234
    assert settings.cap_for(MediaKind.IMAGE) == 1234


def test_allowlist_for_each_kind() -> None:
    settings = MediaIngestSettings()
    assert settings.allowlist_for(MediaKind.IMAGE) == settings.image_mime_allowlist
    assert settings.allowlist_for(MediaKind.AUDIO) == settings.audio_mime_allowlist
    assert settings.allowlist_for(MediaKind.VIDEO) == settings.video_mime_allowlist
    assert settings.allowlist_for(MediaKind.DOCUMENT) == settings.document_mime_allowlist


def test_active_content_is_on_no_default_allowlist() -> None:
    settings = MediaIngestSettings()
    active = {"image/svg+xml", "text/html", "application/xhtml+xml", "text/javascript", "application/xml"}
    for kind in (MediaKind.IMAGE, MediaKind.AUDIO, MediaKind.VIDEO, MediaKind.DOCUMENT):
        assert not (settings.allowlist_for(kind) & active)


def test_an_unidentifiable_binary_type_is_refused_at_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEDIA_INGEST_VIDEO_MIME_ALLOWLIST", '["video/mp4", "video/x-nonexistent"]')
    with pytest.raises(ValidationError, match="video/x-nonexistent"):
        media_ingest_settings()


# -- a thing's own values -----------------------------------------------------


def test_no_own_values_leave_the_installation_s(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEDIA_INGEST_MAX_IMAGE_BYTES", "1234")
    assert media_ingest_over(None) == media_ingest_settings()
    assert media_ingest_over(MediaIngestOwn()) == media_ingest_settings()


def test_an_own_value_wins_and_the_unset_ones_are_the_installation_s() -> None:
    own = MediaIngestOwn.model_validate({"max_image_bytes": 5, "image_mime_allowlist": ["image/png"]})
    settings = media_ingest_over(own)
    assert settings.cap_for(MediaKind.IMAGE) == 5
    assert settings.allowlist_for(MediaKind.IMAGE) == frozenset({"image/png"})
    assert settings.cap_for(MediaKind.VIDEO) == media_ingest_settings().max_video_bytes
    assert settings.allowlist_for(MediaKind.VIDEO) == media_ingest_settings().video_mime_allowlist


def test_every_value_set_wins() -> None:
    values = {
        "max_image_bytes": 1,
        "max_audio_bytes": 2,
        "max_video_bytes": 3,
        "max_document_bytes": 4,
        "image_mime_allowlist": frozenset({"image/tiff"}),
        "audio_mime_allowlist": frozenset({"audio/mpeg"}),
        "video_mime_allowlist": frozenset({"video/3gpp2"}),
        "document_mime_allowlist": frozenset({"text/markdown", "application/pdf"}),
        "document_none_sniff_mime_allowlist": frozenset({"text/markdown"}),
    }
    assert set(values) == set(MediaIngestSettings.model_fields)
    assert media_ingest_over(MediaIngestOwn.model_validate(values)).model_dump() == values


@pytest.mark.parametrize("own_cap", [10, 50 * 1024 * 1024])
def test_max_cap_follows_own_caps_below_and_above_the_installation_s(own_cap: int) -> None:
    own = MediaIngestOwn.model_validate(
        dict.fromkeys(("max_image_bytes", "max_audio_bytes", "max_video_bytes", "max_document_bytes"), own_cap)
    )
    assert media_ingest_settings().max_cap == 25 * 1024 * 1024
    assert media_ingest_over(own).max_cap == own_cap


@pytest.mark.parametrize(
    ("values", "refusal"),
    [
        (
            {"document_none_sniff_mime_allowlist": ["text/made-up"]},
            "MEDIA_INGEST_DOCUMENT_NONE_SNIFF_MIME_ALLOWLIST entries must be on the document allowlist, "
            "got off-list ['text/made-up']",
        ),
        (
            {"video_mime_allowlist": ["video/x-nonexistent"]},
            "MEDIA_INGEST allowlisted video type 'video/x-nonexistent' is identifiable by neither "
            "filetype 1.2.0 nor the ISOBMFF brand matcher",
        ),
    ],
    ids=["none-sniff-off-the-document-list", "unidentifiable"],
)
def test_a_broken_rule_is_refused_alike_at_boot_and_in_own_values(values: dict[str, list[str]], refusal: str) -> None:
    with pytest.raises(ValidationError) as at_boot:
        MediaIngestSettings.model_validate(values)
    assert at_boot.value.errors()[0]["msg"] == f"Value error, {refusal}"
    own = MediaIngestOwn.model_validate(values)
    with pytest.raises(ValueError, match="MEDIA_INGEST") as in_own:
        media_ingest_own_checked(own)
    assert str(in_own.value) == refusal


def test_an_own_unidentified_type_is_held_to_the_installation_s_document_list_where_it_is_checked() -> None:
    own = MediaIngestOwn.model_validate({"document_none_sniff_mime_allowlist": ["text/markdown"]})
    with pytest.raises(ValueError, match=r"document allowlist, got off-list \['text/markdown'\]"):
        media_ingest_own_checked(own)
    settings = media_ingest_over(own)
    assert settings.document_none_sniff_mime_allowlist == frozenset({"text/markdown"})
    assert settings.document_mime_allowlist == media_ingest_settings().document_mime_allowlist


def test_an_own_pair_the_installation_of_now_does_not_fit_is_laid_over_it(monkeypatch: pytest.MonkeyPatch) -> None:
    own = MediaIngestOwn.model_validate({"document_none_sniff_mime_allowlist": ["text/csv"]})
    media_ingest_own_checked(own)
    monkeypatch.setenv("MEDIA_INGEST_DOCUMENT_MIME_ALLOWLIST", '["application/pdf"]')
    monkeypatch.setenv("MEDIA_INGEST_DOCUMENT_NONE_SNIFF_MIME_ALLOWLIST", "[]")
    media_ingest_settings.cache_clear()
    settings = media_ingest_over(own)
    assert settings.document_mime_allowlist == frozenset({"application/pdf"})
    assert settings.document_none_sniff_mime_allowlist == frozenset({"text/csv"})


def test_an_own_document_list_alone_is_accepted_beside_the_installation_s_unidentified_types() -> None:
    pdf_alone = MediaIngestOwn.model_validate({"document_mime_allowlist": ["application/pdf"]})
    assert media_ingest_own_checked(pdf_alone) == media_ingest_over(pdf_alone)
    settings = media_ingest_over(pdf_alone)
    assert settings.document_mime_allowlist == frozenset({"application/pdf"})
    assert settings.document_none_sniff_mime_allowlist == media_ingest_settings().document_none_sniff_mime_allowlist


def test_an_own_unidentified_type_off_the_own_document_list_is_refused() -> None:
    own = MediaIngestOwn.model_validate(
        {"document_mime_allowlist": ["application/pdf"], "document_none_sniff_mime_allowlist": ["text/plain"]}
    )
    with pytest.raises(ValueError, match=r"document allowlist, got off-list \['text/plain'\]"):
        media_ingest_own_checked(own)


@pytest.mark.parametrize("values", [{"pending_ttl_seconds": 5}, {"max_image_bytes": 0}], ids=["unknown", "zero"])
def test_an_unknown_key_and_a_zero_cap_are_refused(values: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        MediaIngestOwn.model_validate(values)


def test_every_field_is_marked_as_a_channel_connection_s_or_a_web_chat_s_own() -> None:
    marks = {name: field.own_of for name, field in registered_fields("MediaIngestSettings").items()}
    assert marks == dict.fromkeys(MediaIngestSettings.model_fields, "channel connection or web chat")
