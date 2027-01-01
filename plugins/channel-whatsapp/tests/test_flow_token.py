"""The token a form carries: what it holds, and what reads as none of this channel's."""

from __future__ import annotations

import pytest

from tai42_channel_whatsapp.flow_token import AskFormToken, NoticeFormToken, read_flow_token

_NUMBER, _PERSON = "10000000000001", "15559990001"


@pytest.mark.parametrize(
    ("token", "wire", "name"),
    [
        (AskFormToken(_NUMBER, _PERSON, "int-1"), f"tai42-f:{_NUMBER}:{_PERSON}:int-1", "int-1"),
        (AskFormToken(_NUMBER, _PERSON, "ask:7:a"), f"tai42-f:{_NUMBER}:{_PERSON}:ask:7:a", "ask:7:a"),
        (
            NoticeFormToken(_NUMBER, "US.13491208655302741918", "hash1", "nonce1", None),
            f"tai42-nf:{_NUMBER}:US.13491208655302741918:hash1:nonce1",
            "hash1",
        ),
        (
            NoticeFormToken(_NUMBER, _PERSON, "hash1", "nonce1", "ref-42"),
            f"tai42-nf:{_NUMBER}:{_PERSON}:hash1:nonce1:ref-42",
            "hash1",
        ),
    ],
)
def test_a_token_reads_back_whole_and_its_name_holds_no_person(token, wire: str, name: str):
    assert token.wire == wire
    assert read_flow_token(wire) == token
    assert token.name == name


def test_two_sends_of_one_ask_less_form_carry_two_tokens():
    one, two = (NoticeFormToken.new(_NUMBER, _PERSON, "hash1", None) for _ in range(2))
    assert one.wire != two.wire


@pytest.mark.parametrize(
    "raw",
    [
        None,
        42,
        "",
        "int-1",
        f"tai42-f:{_NUMBER}:{_PERSON}",
        f"tai42-f:{_NUMBER}::int-1",
        "tai42-nf:hash1:nonce1",
        f"tai42-nf:{_NUMBER}:{_PERSON}:hash1:nonce1:tag:more",
    ],
)
def test_a_value_this_channel_does_not_make_is_no_token(raw: object):
    assert read_flow_token(raw) is None
