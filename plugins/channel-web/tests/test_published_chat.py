"""The page kind ``chat``: its registration, the paths it names and the targets it accepts."""

from __future__ import annotations

import pytest
from tai42_contract.publications import PublishedPageKind

from tai42_channel_web.published_chat import PublishedChat

from .conftest import MOUNT_BASE

_NO_USABLE_IDENTITY = "identity must be a non-blank, ':'-free web route identity of at most 256 characters"


@pytest.fixture
def kind() -> PublishedChat:
    return PublishedChat(MOUNT_BASE)


@pytest.fixture
def alices_route(stub_app) -> str:
    """The identity of a web route ``alice`` reads."""
    stub_app.conversations.readable_routes.add(("web", "assistant", "alice"))
    return "assistant"


def test_the_kind_carries_its_name_label_and_help(kind):
    assert isinstance(kind, PublishedPageKind)
    assert kind.name == "chat"
    assert kind.label == "Chat"
    assert kind.target_help == "The identity of one of your web routes. The chat answers at the new address."


def test_the_page_calls_the_channels_mount_and_the_stored_media(kind):
    assert list(kind.path_prefixes) == ["/api/channels/web/", "/api/interactions/media/"]


@pytest.mark.parametrize(
    ("identity", "path"),
    [
        ("assistant", "/api/channels/web/chat/assistant"),
        ("team/assistant", "/api/channels/web/chat/team%2Fassistant"),
        ("my assistant", "/api/channels/web/chat/my%20assistant"),
    ],
)
def test_the_page_path_holds_the_identity_in_one_encoded_segment(kind, identity, path):
    assert kind.page_path(identity) == path


def test_the_page_path_follows_the_channels_mount():
    kind = PublishedChat("/api/chat-line")
    assert kind.page_path("assistant") == "/api/chat-line/chat/assistant"
    assert kind.path_prefixes[0] == "/api/chat-line/"


@pytest.mark.parametrize("spelled", ["assistant", "  assistant "])
async def test_a_route_the_owner_reads_is_stored_by_its_canonical_identity(kind, alices_route, spelled):
    assert await kind.check_target(spelled, owner="alice") == alices_route


@pytest.mark.parametrize(("target", "owner"), [("assistant", "bob"), ("nobody", "alice")])
async def test_a_route_the_owner_does_not_read_or_that_is_not_there_is_refused(kind, alices_route, target, owner):
    with pytest.raises(ValueError, match=f"^no web route of yours has the identity {target}$"):
        await kind.check_target(target, owner=owner)


@pytest.mark.parametrize("target", [None, "", "   ", "a:b", "a" * 257])
async def test_a_target_that_is_no_usable_identity_is_refused(kind, stub_app, target):
    with pytest.raises(ValueError, match=f"^{_NO_USABLE_IDENTITY}$"):
        await kind.check_target(target, owner="alice")
