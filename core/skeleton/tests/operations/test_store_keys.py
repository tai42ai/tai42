"""The key checks every storage and template operation runs on a caller's key."""

from __future__ import annotations

import pytest

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.store_keys import checked_store_key, writable_store_key

_NAMES = "a key is '/'-separated names with no empty, '.' or '..' segment"
_NO_BACKSLASH_OR_NUL = "a key holds no backslash and no NUL"


def _message(key: str, clause: str) -> str:
    return f"non-canonical store key {key!r}: {clause}"


@pytest.mark.parametrize("key", ["a/b.txt", "x", "inbound-media/2026/a.png"])
def test_a_canonical_key_is_returned(key: str) -> None:
    assert checked_store_key(key) == key


@pytest.mark.parametrize(
    ("key", "clause"),
    [
        *((key, _NAMES) for key in ["./a", "a/../b", "a//b", "a/", "/a", ".", "a/..", "x/.", "../x"]),
        ("a\\b", _NO_BACKSLASH_OR_NUL),
        ("a\x00b", _NO_BACKSLASH_OR_NUL),
    ],
)
def test_a_non_canonical_key_is_a_bad_request_naming_it(key: str, clause: str) -> None:
    with pytest.raises(BadRequestError) as caught:
        checked_store_key(key)
    assert str(caught.value) == _message(key, clause)


@pytest.mark.parametrize("key", ["", None, 5])
def test_an_empty_or_non_string_key_is_a_bad_request(key: object) -> None:
    with pytest.raises(BadRequestError, match="non-empty string"):
        checked_store_key(key)


@pytest.mark.parametrize("key", ["a/b.txt", ".tai42-skills-notes/a.md", "notes/.tai42-skills/a.md"])
def test_a_key_outside_every_own_door_place_is_writable(key: str) -> None:
    assert writable_store_key(key) == key


@pytest.mark.parametrize(
    "key", [".tai42-skills", ".tai42-skills/notes-skill", ".tai42-skills/notes-skill/1.0.0/SKILL.md"]
)
def test_a_key_on_or_under_the_installed_skills_place_is_a_bad_request_naming_its_doors(key: str) -> None:
    with pytest.raises(BadRequestError) as caught:
        writable_store_key(key)
    assert str(caught.value) == (
        f"'{key}' is under the installed skills' place '.tai42-skills', which is written only through "
        "POST /api/marketplace/install, /update, /upgrade-all, /uninstall "
        "and the storage section of POST /api/backup/import"
    )


@pytest.mark.parametrize(("key", "clause"), [("a//b", _NAMES), ("a\\b", _NO_BACKSLASH_OR_NUL)])
def test_a_non_canonical_key_is_refused_before_any_place_is_read(key: str, clause: str) -> None:
    with pytest.raises(BadRequestError) as caught:
        writable_store_key(key)
    assert str(caught.value) == _message(key, clause)
