"""What reads the tool names a kwargs blob handed to an extension branch composes, one layer at a time."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

from tai42_contract.extensions import ExtensionKind
from tai42_contract.tools import ComposedToolRef, ExtensionToolRefsExtractor, ToolRefsExtractor

from tai42_skeleton.tools.binding.extension_schema import reserved_params


def layer_tool_refs(
    kind: ExtensionKind,
    extension_func: Callable[..., Any],
    declared: ExtensionToolRefsExtractor | None,
    extended_tool: str,
    beneath: ToolRefsExtractor | None,
) -> ToolRefsExtractor | None:
    """The extractor of a branch whose outermost layer is ``extension_func``'s, over the tool ``extended_tool``.

    ``declared`` is the extractor the extension registered and ``beneath`` the extended tool's own. A layer
    that presents its own schema answers for the whole blob with ``declared``. Any other layer presents the
    extended tool's parameters, so the names its own parameters hold come first, then those ``beneath``
    reads in the blob, less a wrapper's ``reserved_params``. ``None`` where no layer reads any.
    """
    own = None if declared is None else partial(declared, extended_tool)
    if kind.declares_schema:
        return own
    reserved = reserved_params(extension_func) if kind.preserves_schema else frozenset()
    if beneath is None or (own is None and not reserved):
        return own or beneath

    def composed(kwargs: dict[str, Any]) -> Iterator[ComposedToolRef]:
        if own is not None:
            yield from own(kwargs)
        yield from beneath({name: value for name, value in kwargs.items() if name not in reserved})

    return composed
