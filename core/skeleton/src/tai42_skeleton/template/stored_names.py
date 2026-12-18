"""The stored template ids one templated text names: its own id, or the stored ids its inline body loads.

An inline body's ``{% include %}`` / ``{% import %}`` / ``{% extends %}`` of a literal name loads that
stored file at every render, so it is a stored reference as an id is. A name the body computes at
render time cannot be read before it; a body that does not parse names nothing here, and its
render refuses it.
"""

from __future__ import annotations

from jinja2 import TemplateSyntaxError, meta
from jinja2.sandbox import SandboxedEnvironment
from tai42_contract.template import TemplatedText

_PARSER = SandboxedEnvironment()


def stored_ids_named(text: TemplatedText) -> list[str]:
    """The stored ids ``text`` names, in order, each once: its ``id``, else each literal name its body loads."""
    if text.id is not None:
        return [text.id]
    if not text.content:
        return []
    try:
        parsed = _PARSER.parse(text.content)
    except TemplateSyntaxError:
        return []
    return list(dict.fromkeys(name for name in meta.find_referenced_templates(parsed) if name is not None))


def reads_stored_text(text: TemplatedText) -> bool:
    """Whether a render of ``text`` reads a stored text: its ``id``, or any load its inline body makes.

    A load of a computed name counts, since its target is known only at render time; a body that does
    not parse reads none, and its render refuses it.
    """
    if text.id is not None:
        return True
    if not text.content:
        return False
    try:
        parsed = _PARSER.parse(text.content)
    except TemplateSyntaxError:
        return False
    return any(True for _name in meta.find_referenced_templates(parsed))


__all__ = ["reads_stored_text", "stored_ids_named"]
