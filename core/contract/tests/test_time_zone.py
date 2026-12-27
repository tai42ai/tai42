"""The one validator of a message's time zone, and the carriers that hold one or none."""

from __future__ import annotations

import zoneinfo
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from tai42_contract.channels import ChannelDelivery, ChannelNotification
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import AnswerFormat, InteractionRequest, QuestionFormat
from tai42_contract.time_zone import InvalidTimeZoneError, canonical_time_zone, normalize_optional_time_zone

_FORM = {"type": "object", "properties": {"when": {"type": "string", "format": "date-time"}}}


@pytest.fixture
def system_zones(tmp_path: Path) -> Iterator[Path]:
    """An empty folder standing in for the running system's own zones."""
    before = zoneinfo.TZPATH
    zoneinfo.reset_tzpath([tmp_path])
    yield tmp_path
    zoneinfo.reset_tzpath(before)


@pytest.mark.parametrize("key", ["Asia/Jerusalem", "Europe/Paris", "UTC", " Asia/Jerusalem "])
def test_an_iana_key_is_kept(key: str) -> None:
    assert canonical_time_zone(key) == key.strip()


@pytest.mark.parametrize("bad", ["", " ", "Asia", "Asia/Nowhere", "+02:00", "../UTC", "/etc/passwd"])
def test_any_other_key_is_refused_naming_it(bad: str) -> None:
    with pytest.raises(InvalidTimeZoneError, match="is not an IANA time zone") as refused:
        canonical_time_zone(bad)
    assert repr(bad) in str(refused.value)


@pytest.mark.parametrize("name", ["localtime", "posixrules", "Factory"])
def test_a_file_among_the_zones_that_names_no_place_is_refused(name: str, system_zones: Path) -> None:
    (system_zones / name).write_bytes(files("tzdata").joinpath("zoneinfo", "Europe", "Paris").read_bytes())
    assert ZoneInfo.no_cache(name).utcoffset(datetime(2026, 1, 1)) == timedelta(hours=1)
    with pytest.raises(InvalidTimeZoneError, match=f"'{name}' is not an IANA time zone"):
        canonical_time_zone(name)


def test_no_zone_stays_no_zone() -> None:
    assert normalize_optional_time_zone(None) is None


def _delivery(**extra: Any) -> ChannelDelivery:
    return ChannelDelivery(
        interaction_id="i",
        question="When?",
        answer_format="text",
        callback_url="https://x.test/c",
        timeout_at=datetime.now(UTC),
        sensitive=False,
        **extra,
    )


def _notification(**extra: Any) -> ChannelNotification:
    return ChannelNotification(message="When?", schema=_FORM, **extra)


def _part(**extra: Any) -> AnswerPart:
    return AnswerPart(message="When?", schema=_FORM, **extra)


def _question(**extra: Any) -> QuestionFormat:
    return QuestionFormat(answer_format=AnswerFormat.FORM, format_payload={"schema": _FORM}, **extra)


def _request(**extra: Any) -> InteractionRequest:
    now = datetime.now(UTC)
    asked = {"interaction_id": "i", "group_id": "g", "question": "When?", "reply_to": "r", "created_at": now}
    return InteractionRequest(**asked, timeout_at=now, **extra)


@pytest.mark.parametrize("carrier", [_delivery, _notification, _part, _question, _request])
def test_every_carrier_holds_a_known_zone_or_none(carrier: Any) -> None:
    assert carrier().time_zone is None
    assert carrier(time_zone="Asia/Jerusalem").time_zone == "Asia/Jerusalem"
    with pytest.raises(ValidationError, match="is not an IANA time zone"):
        carrier(time_zone="Asia/Nowhere")


@pytest.mark.parametrize("carrier", [ChannelNotification, AnswerPart])
def test_a_message_without_a_form_carries_no_zone(carrier: Any) -> None:
    with pytest.raises(ValidationError, match=r"time.zone"):
        carrier(message="Hello", time_zone="Asia/Jerusalem")
