"""``roots_reaching_each`` and ``reached_from``: what held texts reach, walking forward from the held texts only."""

from __future__ import annotations

import pytest
from tai42_kit.settings import NotConfiguredError, require

from tai42_skeleton.template.include_reach import ReferencesOf, reached_from, reaches, roots_reaching_each
from tai42_skeleton.template.render_cache import TemplateReferences


class _Texts:
    """References by id, recording each id read; an id it does not hold holds no template."""

    def __init__(self, references: dict[str, TemplateReferences]) -> None:
        self._references = references
        self.read: list[str] = []

    async def __call__(self, template_id: str) -> TemplateReferences | None:
        self.read.append(template_id)
        return self._references.get(template_id)


_READ_ALL: frozenset[str] = frozenset()


def _names(*literal: str, computed: bool = False) -> TemplateReferences:
    return TemplateReferences(frozenset(literal), computed)


async def test_a_root_among_the_targets_is_read_and_reaches_itself_only_where_a_text_names_it() -> None:
    texts = _Texts({"a": _names("b"), "b": _names("a")})

    lone = _Texts({"a": _names("b")})
    assert await roots_reaching_each(frozenset({"a"}), frozenset({"a", "c"}), _READ_ALL, lone) == {
        "a": frozenset(),
        "c": frozenset(),
    }
    assert await roots_reaching_each(frozenset({"a"}), frozenset({"a", "b"}), _READ_ALL, texts) == {
        "a": frozenset({"a"}),
        "b": frozenset({"a"}),
    }
    assert sorted(texts.read) == ["a", "b"]


async def test_a_root_reaches_a_target_at_depth_two() -> None:
    texts = _Texts({"top": _names("a"), "a": _names("b"), "b": _names(), "other": _names("x")})

    assert await roots_reaching_each(frozenset({"top", "other"}), frozenset({"b"}), _READ_ALL, texts) == {
        "b": frozenset({"top"})
    }
    assert sorted(texts.read) == ["a", "b", "other", "top", "x"]


async def test_a_cycle_ends_and_each_text_is_read_once() -> None:
    texts = _Texts({"a": _names("b"), "b": _names("a", "c"), "c": _names("a")})

    assert await roots_reaching_each(frozenset({"a", "c"}), frozenset({"t"}), _READ_ALL, texts) == {"t": frozenset()}
    assert sorted(texts.read) == ["a", "b", "c"]


async def test_an_id_that_holds_no_template_reaches_nothing() -> None:
    texts = _Texts({"top": _names("gone")})

    assert await roots_reaching_each(frozenset({"top"}), frozenset({"t"}), _READ_ALL, texts) == {"t": frozenset()}
    assert sorted(texts.read) == ["gone", "top"]


async def test_a_name_given_by_an_expression_links_nothing_and_literal_siblings_are_followed() -> None:
    texts = _Texts({"top": _names("a", computed=True), "a": _names("t")})

    assert await roots_reaching_each(frozenset({"top"}), frozenset({"t"}), _READ_ALL, texts) == {
        "t": frozenset({"top"})
    }
    assert await roots_reaching_each(frozenset({"top"}), frozenset({"x"}), _READ_ALL, texts) == {"x": frozenset()}


async def test_each_target_is_answered_with_the_roots_reaching_it_alone() -> None:
    texts = _Texts({"top": _names("a"), "other": _names("mid"), "mid": _names("b")})

    assert await roots_reaching_each(frozenset({"top", "other"}), frozenset({"a", "b"}), _READ_ALL, texts) == {
        "a": frozenset({"top"}),
        "b": frozenset({"other"}),
    }
    assert sorted(texts.read) == ["a", "b", "mid", "other", "top"]


async def test_no_unread_id_is_read_as_a_root_or_as_a_text_a_root_reaches() -> None:
    texts = _Texts({"x": _names("m"), "m": _names("n"), "n": _names(), "other": _names("m")})

    assert await roots_reaching_each(frozenset({"x", "m", "other"}), frozenset({"m"}), frozenset({"m"}), texts) == {
        "m": frozenset({"x", "other"}),
    }
    assert sorted(texts.read) == ["other", "x"]


async def test_a_target_is_read_through_so_a_root_reaches_what_it_includes() -> None:
    texts = _Texts({"top": _names("t"), "t": _names("u")})

    assert await roots_reaching_each(frozenset({"top"}), frozenset({"t", "u"}), _READ_ALL, texts) == {
        "t": frozenset({"top"}),
        "u": frozenset({"top"}),
    }
    assert sorted(texts.read) == ["t", "top", "u"]


async def test_the_reached_set_holds_every_literal_name_at_any_depth_each_text_read_once() -> None:
    texts = _Texts({"top": _names("a"), "a": _names("b", "top"), "b": _names("c", computed=True), "other": _names()})

    assert await reached_from(frozenset({"top", "other"}), texts) == frozenset({"a", "b", "c", "top"})
    assert sorted(texts.read) == ["a", "b", "c", "other", "top"]


async def _unset(template_id: str) -> TemplateReferences | None:
    require(None, "sample storage", "SAMPLE_STORAGE_ROOT")
    raise AssertionError


async def _one_unreachable(template_id: str) -> TemplateReferences | None:
    if template_id == "b":
        raise OSError("b unreachable")
    return _names()


async def _each_unreachable(template_id: str) -> TemplateReferences | None:
    raise OSError(f"{template_id} unreachable")


async def _roots_reaching_each(references_of: ReferencesOf) -> object:
    return await roots_reaching_each(frozenset({"a", "b"}), frozenset({"t"}), _READ_ALL, references_of)


async def _reaches(references_of: ReferencesOf) -> object:
    return await reaches(frozenset({"a", "b"}), "t", references_of)


async def _reached_from(references_of: ReferencesOf) -> object:
    return await reached_from(frozenset({"a", "b"}), references_of)


@pytest.mark.parametrize(
    "walk", [_roots_reaching_each, _reaches, _reached_from], ids=["roots_reaching_each", "reaches", "reached_from"]
)
async def test_an_unset_provider_setting_propagates_as_itself_for_several_reads(walk) -> None:
    with pytest.raises(NotConfiguredError, match=r"^sample storage is not configured: set SAMPLE_STORAGE_ROOT\.$"):
        await walk(_unset)


@pytest.mark.parametrize(
    "walk", [_roots_reaching_each, _reaches, _reached_from], ids=["roots_reaching_each", "reaches", "reached_from"]
)
async def test_a_lone_read_failure_among_several_propagates_as_itself(walk) -> None:
    with pytest.raises(OSError, match=r"^b unreachable$"):
        await walk(_one_unreachable)


@pytest.mark.parametrize(
    "walk", [_roots_reaching_each, _reaches, _reached_from], ids=["roots_reaching_each", "reaches", "reached_from"]
)
async def test_read_failures_that_land_together_propagate_as_their_group(walk) -> None:
    with pytest.raises(ExceptionGroup) as caught:
        await walk(_each_unreachable)
    assert sorted(str(error) for error in caught.value.exceptions) == ["a unreachable", "b unreachable"]
