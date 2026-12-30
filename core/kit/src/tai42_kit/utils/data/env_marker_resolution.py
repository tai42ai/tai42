"""A YAML document read with its ``!ENV`` markers resolved to the values of an env.

The one run-time reader of the grammar :mod:`tai42_kit.utils.data.env_markers` defines. A marker is
the ``!ENV`` tag on a scalar, or the same marker written as text (``"!ENV ${VAR}"``): a document read
as written holds one string for both.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final

import yaml

from tai42_kit.utils.data.env_markers import ENV_MARKER_PREFIX, ENV_REF, is_env_marker

if TYPE_CHECKING:
    from collections.abc import Mapping

#: What a required variable that is not set resolves to.
_UNSET: Final = "N/A"
_TYPE_TAG: Final = re.compile(r"tag:yaml\.org,2002:\w+\s")


class _MarkerLoader(yaml.SafeLoader):
    """A YAML loader whose ``!ENV`` markers read ``env``."""

    def __init__(self, text: str, env: Mapping[str, str]) -> None:
        super().__init__(text)
        self.env = env


def _resolved(loader: _MarkerLoader, node: yaml.ScalarNode, expression: str) -> Any:
    """``expression`` with its variables' values in it, or the typed value where it carries a type tag.

    A typed marker resolves its first variable alone.
    """
    type_tag = "".join(_TYPE_TAG.findall(expression))
    text = expression.replace(type_tag, "")
    for ref in list(ENV_REF.finditer(text)):
        default = _UNSET if ref[2] is None else ref[2][1:]
        text = text.replace(ref[0], loader.env.get(ref[1], default))
        if type_tag:
            node.value, node.tag = text, type_tag.strip()
            # The plain loader's constructor: a value that reads as a marker is not resolved again.
            return yaml.SafeLoader.yaml_constructors[node.tag](loader, node)
    return text


def _construct_tagged(loader: _MarkerLoader, node: yaml.ScalarNode) -> Any:
    return _resolved(loader, node, loader.construct_scalar(node))


def _construct_text(loader: _MarkerLoader, node: yaml.ScalarNode) -> Any:
    text = loader.construct_yaml_str(node)
    return _resolved(loader, node, text.removeprefix(ENV_MARKER_PREFIX)) if is_env_marker(text) else text


_MarkerLoader.add_constructor(ENV_MARKER_PREFIX.strip(), _construct_tagged)
_MarkerLoader.add_constructor("tag:yaml.org,2002:str", _construct_text)


def resolve_markers(text: str, env: Mapping[str, str]) -> Any:
    """The document YAML ``text`` holds, each ``!ENV`` marker resolved against ``env``; ``None`` for an empty one."""
    loader = _MarkerLoader(text, env)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


__all__ = ["resolve_markers"]
