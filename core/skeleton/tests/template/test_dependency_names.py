"""The dependency names kept per parsed stored template: the closure they name, their forgetting, their bound."""

from __future__ import annotations

from tai42_skeleton.template.dependency_names import DependencyNames


def test_the_closure_walks_every_kept_name_from_the_roots() -> None:
    names = DependencyNames(max_size=None)
    names.remember("page", frozenset({"a", "b"}))
    names.remember("a", frozenset({"nested", "page"}))
    assert names.closure(["page"]) == {"page", "a", "b", "nested"}
    assert names.closure(["unknown"]) == {"unknown"}


def test_a_forgotten_template_names_nothing_more() -> None:
    names = DependencyNames(max_size=None)
    names.remember("dir/page", frozenset({"a"}))
    names.remember("other", frozenset({"b"}))
    names.forget(lambda template_id: template_id.startswith("dir/"))
    assert names.closure(["dir/page", "other"]) == {"dir/page", "other", "b"}


def test_past_its_bound_the_least_recently_used_is_dropped() -> None:
    names = DependencyNames(max_size=1)
    names.remember("first", frozenset({"a"}))
    names.remember("second", frozenset({"b"}))
    assert names.closure(["first", "second"]) == {"first", "second", "b"}


def test_a_bound_of_zero_keeps_nothing() -> None:
    names = DependencyNames(max_size=0)
    names.remember("page", frozenset({"a"}))
    assert names.closure(["page"]) == {"page"}
