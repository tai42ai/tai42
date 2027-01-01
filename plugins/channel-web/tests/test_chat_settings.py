"""One web chat's own settings: the record's shape and store, and its values over the installation's."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.settings import reset_all_settings

from tai42_channel_web.chat_settings import chat_settings
from tai42_channel_web.settings import web_settings
from tai42_channel_web.store.chat_settings import (
    ChatSettingsRecordError,
    WebChatSettings,
    clear_chat_settings,
    get_chat_settings,
    list_chat_settings,
    set_chat_settings,
)

from .conftest import IDENTITY, OTHER_IDENTITY, FakeRedis

pytestmark = pytest.mark.usefixtures("web_env")

_ALL_SET: dict[str, Any] = {
    "page_title": "Assistant",
    "transcript_ttl_seconds": 3600,
    "transcript_max_entries": 50,
    "session_ttl_seconds": 7200,
    "max_answer_retries": 2,
    "max_attachments_per_message": 3,
}
_NOTHING: list[dict[str, Any]] = [{}, dict.fromkeys(_ALL_SET), {"media": {}}, {"media": {"max_image_bytes": None}}]


def _own(**members: Any) -> WebChatSettings:
    return WebChatSettings.model_validate(members)


@pytest.mark.parametrize("body", _NOTHING)
def test_a_record_that_sets_nothing_is_refused(body: dict[str, Any]):
    with pytest.raises(ValidationError, match="at least one value"):
        WebChatSettings.model_validate(body)


def test_a_member_that_is_no_setting_of_a_chat_is_refused():
    with pytest.raises(ValidationError, match="keepalive_seconds"):
        _own(page_title="Assistant", keepalive_seconds=5)


@pytest.mark.parametrize("member", [name for name in _ALL_SET if name != "page_title"])
def test_a_member_keeps_the_constraint_of_the_installation_s_setting(member: str):
    with pytest.raises(ValidationError, match=member):
        _own(**{member: 0})


def test_an_empty_media_beside_a_set_member_is_unset():
    assert _own(page_title="Assistant", media={}) == _own(page_title="Assistant")


@pytest.mark.parametrize("media", [{"max_image_bytes": 0}, {"max_pages": 5}])
def test_media_keeps_the_constraints_and_members_of_the_media_settings(media: dict[str, Any]):
    with pytest.raises(ValidationError, match="media"):
        _own(media=media)


async def test_media_is_stored_and_read_back_with_its_set_members_alone(fake_redis: FakeRedis):
    media = {"max_image_bytes": 5, "image_mime_allowlist": ["image/png"]}
    await set_chat_settings(IDENTITY, _own(media=media))
    assert json.loads(fake_redis.store[f"channel:web:settings:{IDENTITY}"]) == {"media": media}
    stored = await get_chat_settings(IDENTITY)
    assert stored is not None
    assert stored.media == MediaIngestOwn.model_validate(media)


async def test_set_then_get_returns_the_identity_settings(fake_redis: FakeRedis):
    await set_chat_settings(IDENTITY, _own(page_title="Assistant"))
    assert await get_chat_settings(IDENTITY) == _own(page_title="Assistant")
    assert await get_chat_settings(OTHER_IDENTITY) is None


async def test_settings_are_stored_one_key_per_identity_without_unset_members(fake_redis: FakeRedis):
    await set_chat_settings(IDENTITY, _own(page_title="Assistant", max_answer_retries=2))
    stored = json.loads(fake_redis.store[f"channel:web:settings:{IDENTITY}"])
    assert stored == {"page_title": "Assistant", "max_answer_retries": 2}


async def test_set_replaces_the_whole_record(fake_redis: FakeRedis):
    await set_chat_settings(IDENTITY, _own(page_title="Assistant"))
    await set_chat_settings(IDENTITY, _own(max_answer_retries=2))
    assert await get_chat_settings(IDENTITY) == _own(max_answer_retries=2)


async def test_clear_removes_only_that_identity(fake_redis: FakeRedis):
    await set_chat_settings(IDENTITY, _own(page_title="one"))
    await set_chat_settings(OTHER_IDENTITY, _own(page_title="two"))
    assert await clear_chat_settings(IDENTITY) is True
    assert await get_chat_settings(IDENTITY) is None
    assert await get_chat_settings(OTHER_IDENTITY) == _own(page_title="two")
    assert await clear_chat_settings(IDENTITY) is False


async def test_list_returns_every_identity_verbatim_glob_characters_included(fake_redis: FakeRedis):
    identities = ("site*", "site?", "site[a]", "site")
    for identity in identities:
        await set_chat_settings(identity, _own(page_title=identity))
    fake_redis.store["channel:web:other:site"] = "{}"
    assert await list_chat_settings() == {identity: _own(page_title=identity) for identity in identities}


@pytest.mark.parametrize("stored", ["{}", "not json", json.dumps({"max_answer_retries": 0})])
async def test_a_corrupt_stored_record_is_refused_loudly(fake_redis: FakeRedis, stored: str):
    fake_redis.store[f"channel:web:settings:{IDENTITY}"] = stored
    with pytest.raises(ChatSettingsRecordError, match=IDENTITY):
        await get_chat_settings(IDENTITY)
    with pytest.raises(ChatSettingsRecordError, match=IDENTITY):
        await list_chat_settings()
    with pytest.raises(ChatSettingsRecordError, match=IDENTITY):
        await chat_settings(IDENTITY)


async def test_a_chat_with_no_settings_of_its_own_has_the_installation_s(fake_redis: FakeRedis):
    await set_chat_settings(OTHER_IDENTITY, _own(**_ALL_SET))
    assert await chat_settings(IDENTITY) == web_settings()


async def test_a_set_value_wins_and_the_rest_stay_the_installation_s(
    fake_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("CHANNEL_WEB_PAGE_TITLE", "Console")
    monkeypatch.setenv("CHANNEL_WEB_MAX_ANSWER_RETRIES", "4")
    reset_all_settings()
    # Above the installation's value: that value is a default, not a ceiling.
    await set_chat_settings(IDENTITY, _own(max_answer_retries=9))
    assert await chat_settings(IDENTITY) == web_settings().model_copy(update={"max_answer_retries": 9})


async def test_every_setting_of_its_own_wins(fake_redis: FakeRedis):
    await set_chat_settings(IDENTITY, _own(**_ALL_SET, media={"max_image_bytes": 5}))
    assert await chat_settings(IDENTITY) == web_settings().model_copy(update=_ALL_SET)
