"""The sandboxed engine a render runs in."""

from __future__ import annotations

from collections.abc import Callable

from tai42_skeleton.template.reads import RecordingEnvironment, StoredTextLoader
from tai42_skeleton.template.render_cache import TimedSource, source_references
from tai42_skeleton.template.render_locale import list_format


def render_engine(
    load: Callable[[str], str | TimedSource | None],
    check_load: Callable[[str, str | None], None],
    on_loaded: Callable[[str, frozenset[str]], None],
) -> RecordingEnvironment:
    """The sandboxed engine every render runs in, resolving through ``load`` each dependency ``check_load`` passes.

    Template text is an authoring surface (hook condition/expr, stored/inline renders), so the
    sandbox blocks dunder and unsafe-callable access: a traversal like
    ``{{ ''.__class__.__mro__[1].__subclasses__() }}`` raises SecurityError instead of reaching host
    primitives. The locale-aware list formatter reads the render's resolved locale from the reserved
    context key, never a template arg.
    """
    loader = StoredTextLoader(load, lambda env, source: source_references(env, source).literal)
    env = RecordingEnvironment(loader=loader, check_load=check_load, on_loaded=on_loaded)
    env.filters["list_format"] = list_format
    return env


__all__ = ["render_engine"]
