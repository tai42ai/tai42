"""The formats a person may choose: what the deployment accepts and plain text, each with its label and kind."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.interactions import MediaKind
from tai42_contract.media_formats import MediaFormat
from tai42_kit.interactions import media_ingest_settings

from tai42_skeleton.media_formats.formats import format_label, offered_formats, pair_label


@pytest.fixture(autouse=True)
def _settings_read_anew() -> Iterator[None]:
    media_ingest_settings.cache_clear()
    yield
    media_ingest_settings.cache_clear()


def test_the_default_formats_stand_by_kind_and_label() -> None:
    offered = offered_formats()
    assert [each.label for each in offered] == [
        *("CSV", "Excel", "PDF", "PowerPoint", "Text", "Word"),
        *("GIF image", "JPEG image", "PNG image", "WebP image"),
        *("AAC audio", "AMR audio", "MP3 audio", "MP4 audio", "OGG audio"),
        *("3GP video", "MP4 video", "QuickTime video"),
    ]
    assert MediaFormat(format="text/plain", label="Text", kind=MediaKind.DOCUMENT) in offered


def test_the_deployments_own_lists_are_read_and_text_is_always_there(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEDIA_INGEST_DOCUMENT_MIME_ALLOWLIST", '["application/rtf"]')
    monkeypatch.setenv("MEDIA_INGEST_DOCUMENT_NONE_SNIFF_MIME_ALLOWLIST", "[]")
    monkeypatch.setenv("MEDIA_INGEST_IMAGE_MIME_ALLOWLIST", '["image/png"]')
    monkeypatch.setenv("MEDIA_INGEST_AUDIO_MIME_ALLOWLIST", "[]")
    monkeypatch.setenv("MEDIA_INGEST_VIDEO_MIME_ALLOWLIST", "[]")
    assert offered_formats() == [
        MediaFormat(format="text/plain", label="Text", kind=MediaKind.DOCUMENT),
        MediaFormat(format="application/rtf", label="application/rtf", kind=MediaKind.DOCUMENT),
        MediaFormat(format="image/png", label="PNG image", kind=MediaKind.IMAGE),
    ]


def test_a_format_without_a_label_reads_as_its_type() -> None:
    assert (format_label("application/pdf"), format_label("application/rtf")) == ("PDF", "application/rtf")


def test_a_pair_reads_as_the_words_of_its_two_formats() -> None:
    assert pair_label("application/pdf", "text/plain") == "PDF to Text"
    assert pair_label("application/rtf", "text/plain") == "application/rtf to Text"
