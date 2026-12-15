"""A session's reply to an address goes out through the one sender the app sets; none set is an error."""

from __future__ import annotations

import pytest

from tai42_skeleton.sessions import address_reply
from tai42_skeleton.sessions.address_reply import SessionReply, send_address_reply, set_address_reply_sender

_REPLY = SessionReply(reply_id="session-s1-7", route_name="line", address="+15550002222", text="hi")


async def test_a_reply_goes_out_through_the_sender_the_app_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(address_reply, "_sender", None)
    sent: list[SessionReply] = []

    async def sender(reply: SessionReply) -> None:
        sent.append(reply)

    set_address_reply_sender(sender)
    await send_address_reply(_REPLY)

    assert sent == [_REPLY]


async def test_a_reply_with_no_sender_set_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(address_reply, "_sender", None)

    with pytest.raises(RuntimeError, match="session reply session-s1-7 has no sender"):
        await send_address_reply(_REPLY)


def test_a_reply_carries_its_text_or_a_line_exactly_one() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        SessionReply(reply_id="r", route_name="line", address="+1", text="hi", line="error")


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"session_id": "s1"}, id="session alone"),
        pytest.param({"turn_message_id": "m-1"}, id="turn alone"),
    ],
)
def test_a_reply_names_its_turn_and_its_session_together(fields: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="together"):
        SessionReply(reply_id="r", route_name="line", address="+1", text="hi", **fields)  # type: ignore[arg-type]


def test_a_catalogue_line_names_no_turn() -> None:
    with pytest.raises(ValueError, match="names no turn"):
        SessionReply(
            reply_id="r", route_name="line", address="+1", text=None, line="error", session_id="s1", turn_message_id="m"
        )
