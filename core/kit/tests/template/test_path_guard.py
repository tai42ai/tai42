"""The store-key guard: the contract's one key rule, refused as the guard's own error."""

from __future__ import annotations

import pytest

from tai42_kit.template.path_guard import UnsafeTemplatePathError, safe_template_path


@pytest.mark.parametrize("key", ["prompts/hello.j2", "a/..b/c..", "name"])
def test_a_canonical_key_is_returned_as_given(key: str) -> None:
    assert safe_template_path(key) == key


@pytest.mark.parametrize("value", [None, "", 3, b"a/b"])
def test_a_value_that_is_no_non_empty_string_is_refused(value: object) -> None:
    with pytest.raises(UnsafeTemplatePathError, match=r"^path must be a non-empty string$"):
        safe_template_path(value)


@pytest.mark.parametrize("key", ["/etc/passwd", "../x", "a/../../x", "a//b", "a/", "./x"])
def test_a_key_with_a_segment_that_is_no_name_is_refused(key: str) -> None:
    with pytest.raises(UnsafeTemplatePathError) as caught:
        safe_template_path(key)
    assert str(caught.value) == (
        f"non-canonical store key {key!r}: a key is '/'-separated names with no empty, '.' or '..' segment"
    )


@pytest.mark.parametrize("key", ["a\\..\\..\\x", "a\x00b"])
def test_a_key_holding_a_backslash_or_a_nul_is_refused(key: str) -> None:
    with pytest.raises(UnsafeTemplatePathError) as caught:
        safe_template_path(key)
    assert str(caught.value) == f"non-canonical store key {key!r}: a key holds no backslash and no NUL"
