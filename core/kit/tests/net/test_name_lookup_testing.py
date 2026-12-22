"""The table-answered name lookup: a name's addresses, an address as itself, every other name unknown."""

from __future__ import annotations

import socket

import pytest

from tai42_kit.net.name_lookup_testing import lookup_answer, lookup_answering


def test_an_answer_is_one_tcp_entry_per_address_of_its_own_family_in_order() -> None:
    assert lookup_answer(["192.0.2.1", "2001:db8::1"]) == [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.1", 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2001:db8::1", 0, 0, 0)),
    ]


def test_a_name_of_the_table_is_answered_with_its_addresses() -> None:
    lookup = lookup_answering({"host.example.test": ["192.0.2.1", "192.0.2.2"]})
    assert lookup("host.example.test", None) == lookup_answer(["192.0.2.1", "192.0.2.2"])


def test_an_address_is_answered_as_itself() -> None:
    assert lookup_answering({})("2001:db8::7", 443) == lookup_answer(["2001:db8::7"])


def test_a_name_the_table_lacks_is_unknown() -> None:
    with pytest.raises(socket.gaierror) as failed:
        lookup_answering({"host.example.test": ["192.0.2.1"]})("other.example.test", None)
    assert failed.value.errno == socket.EAI_NONAME


def test_the_table_is_read_at_each_lookup() -> None:
    answers: dict[str, list[str]] = {}
    lookup = lookup_answering(answers)
    answers["late.example.test"] = ["192.0.2.9"]
    assert lookup("late.example.test") == lookup_answer(["192.0.2.9"])
    del answers["late.example.test"]
    with pytest.raises(socket.gaierror):
        lookup("late.example.test")
