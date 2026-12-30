"""The stored template ids one templated text names: its own id, or the stored ids its inline body loads.

Each literal name an inline body's ``{% include %}`` / ``{% import %}`` / ``{% extends %}`` gives is a
stored reference as an id is, one under ``ignore missing`` or in a list included: a save that checks
stored ids needs every one of them stored. The body of a stored file is not read here, so the names it
loads are not checked so: there ``ignore missing`` and a list work as the render reads them. A name an
inline body computes at render time cannot be read before it, yet the body still loads a stored text.
A body that does not parse names nothing here, and its render refuses it.
"""

from __future__ import annotations

from jinja2 import TemplateSyntaxError, meta, nodes
from jinja2.sandbox import SandboxedEnvironment
from tai42_contract.template import TemplatedText

_PARSER = SandboxedEnvironment()


def _loaded_names(content: str, *, required_only: bool = False) -> list[str | None]:
    """Each name ``content`` loads, ``None`` for one it computes; nothing when it does not parse.

    With ``required_only``, a name loaded under ``ignore missing`` is left out.
    """
    try:
        parsed = _PARSER.parse(content)
    except TemplateSyntaxError:
        return []
    if required_only:
        for include in parsed.find_all(nodes.Include):
            if include.ignore_missing:
                include.template = nodes.List([])
    return list(meta.find_referenced_templates(parsed))


def stored_ids_named(text: TemplatedText, *, required_only: bool = False) -> list[str]:
    """The stored ids ``text`` names, in order, each once: its ``id``, else each literal name its body loads.

    With ``required_only``, an id its body loads only under ``ignore missing`` is left out.
    """
    if text.id is not None:
        return [text.id]
    if not text.content:
        return []
    return list(
        dict.fromkeys(name for name in _loaded_names(text.content, required_only=required_only) if name is not None)
    )


def reads_stored_text(text: TemplatedText) -> bool:
    """Whether a render of ``text`` reads a stored text: its ``id``, or a literal or computed name its body loads."""
    if text.id is not None:
        return True
    return bool(text.content) and bool(_loaded_names(text.content))


__all__ = ["reads_stored_text", "stored_ids_named"]
