"""Comment-preserving YAML utilities for manifest loading and writing.

Manifests are hand-authored AND machine-edited, so writes must keep comments,
key ordering, and formatting intact. The helpers here use a ruamel.yaml
round-trip (``rt``) pipeline for exactly that, while keeping ``!ENV`` tags alive
as ``"!ENV <value>"`` marker strings so a resolved value never bakes to disk. The run-time
read, which resolves the markers, stands beside them.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from io import StringIO
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedBase, CommentedMap, merge_attrib
from ruamel.yaml.constructor import RoundTripConstructor
from ruamel.yaml.nodes import ScalarNode
from ruamel.yaml.representer import RoundTripRepresenter
from ruamel.yaml.scalarstring import PlainScalarString
from ruamel.yaml.tokens import CommentToken

from tai42_kit.utils.data.env_markers import ENV_MARKER_PREFIX

# ---------------------------------------------------------------------------
# !ENV marker convention
# ---------------------------------------------------------------------------

_ENV_TAG = "!ENV"


_TEXT_TAG = "tag:yaml.org,2002:str"


@cache
def _runtime_tag_reader() -> Callable[[str], str]:
    """The run-time read's own rule for the type of a text written without quotes.

    PyYAML reads the manifest at run time and follows YAML 1.1; ruamel.yaml, which writes it, follows
    YAML 1.2. PyYAML is imported with the first manifest: a process that handles none never pays for it.
    """
    import yaml

    resolver = yaml.resolver.Resolver()
    return lambda plain: resolver.resolve(yaml.ScalarNode, plain, (True, False))


def _runtime_reads_as_text(plain: str) -> bool:
    """Whether the run-time read of ``plain``, written without quotes, is text and not ``NO`` -> ``False``."""
    return _runtime_tag_reader()(plain) == _TEXT_TAG


def _construct_text(constructor: RoundTripConstructor, node: ScalarNode) -> str:
    """Read a text scalar, marking an unquoted one the run-time read takes as another type to stay unquoted."""
    value = constructor.construct_yaml_str(node)
    if type(value) is str and not node.style and not _runtime_reads_as_text(value):
        return PlainScalarString(value)
    return value


def _construct_env_marker(constructor: RoundTripConstructor, node: ScalarNode) -> str:
    """Turn an ``!ENV`` tagged scalar into a ``"!ENV <value>"`` marker string."""
    value = constructor.construct_scalar(node)
    return f"{ENV_MARKER_PREFIX}{value}"


def _represent_env_marker(representer: RoundTripRepresenter, data: str) -> ScalarNode:
    """Emit a ``"!ENV <value>"`` marker string as a genuine ``!ENV`` YAML tag.

    A string of the form ``"!ENV <value>"`` becomes an ``!ENV``-tagged scalar
    (``key: !ENV <value>``) so it reloads through :func:`load_manifest` as the
    same marker. A string the run-time read would take as another type is quoted, so it
    reads back as the same text. Every other string uses the default round-trip representation.
    """
    if data.startswith(ENV_MARKER_PREFIX):
        return representer.represent_scalar(_ENV_TAG, data[len(ENV_MARKER_PREFIX) :])
    if not _runtime_reads_as_text(data):
        return representer.represent_scalar(_TEXT_TAG, data, style="'")
    return RoundTripRepresenter.represent_str(representer, data)


class _ManifestConstructor(RoundTripConstructor):
    """Round-trip constructor that reads ``!ENV`` tags as marker strings."""


class _ManifestRepresenter(RoundTripRepresenter):
    """Round-trip representer that writes ``!ENV`` marker strings as tags."""


_ManifestConstructor.add_constructor(_ENV_TAG, _construct_env_marker)
_ManifestConstructor.add_constructor(_TEXT_TAG, _construct_text)
_ManifestRepresenter.add_representer(str, _represent_env_marker)


def _make_yaml() -> YAML:
    """Build a round-trip ``YAML`` engine configured to the manifest style.

    An engine keeps its reader, scanner, parser and emitter state between the calls it
    serves, so every load and dump builds its own: concurrent threads never share one.
    """
    engine = YAML(typ="rt")
    engine.Constructor = _ManifestConstructor
    engine.Representer = _ManifestRepresenter
    # Two-space block sequences indented under their parent key (``  - item``),
    # matching the hand-authored manifest style so round-trip diffs stay minimal.
    engine.indent(mapping=2, sequence=4, offset=2)
    engine.preserve_quotes = True
    return engine


# ---------------------------------------------------------------------------
# Load / dump
# ---------------------------------------------------------------------------


def _empty_document(text: str) -> CommentedMap:
    """The empty mapping of a manifest ``text`` that holds no value, carrying the comment lines of ``text``."""
    kept = [line for line in text.splitlines() if not line.strip() or line.lstrip().startswith("#")]
    if not any(line.strip() for line in kept):
        return CommentedMap()
    return _make_yaml().load("\n".join([*kept, "{}\n"]))


class ManifestShapeError(TypeError):
    """A manifest whose top-level document is not a mapping."""


def load_manifest(text: str) -> CommentedMap:
    """Parse manifest YAML into a round-trip document.

    Comments, key ordering, and formatting are preserved for a later round trip,
    and every ``!ENV <expr>`` node becomes a ``"!ENV <expr>"`` marker string.

    Args:
        text: The manifest YAML source.

    Returns:
        The round-trip mapping. An empty document yields an empty mapping, which keeps the
        comments of a text that holds nothing else.

    Raises:
        ManifestShapeError: If the top-level document is not a mapping.
    """
    data = _make_yaml().load(text)
    if data is None:
        return _empty_document(text)
    if not isinstance(data, CommentedMap):
        raise ManifestShapeError(f"Manifest must be a mapping, got {type(data).__name__}.")
    return data


class ManifestTagError(ValueError):
    """A manifest value its YAML tag does not take, named by the fault the tag's own type raised."""

    def __init__(self, fault: Exception) -> None:
        """Name the type of ``fault`` alone: its words quote the value."""
        super().__init__(f"a value its YAML tag does not take ({type(fault).__name__})")


def parse_manifest_expanded(text: str) -> Any:
    """Parse manifest YAML with its ``!ENV`` markers expanded to the process env's values — the runtime view.

    A text that holds no value, an empty file included, is an empty manifest. A document of another type
    than a mapping is returned as it is, for the caller to refuse.

    Raises:
        yaml.YAMLError: If the text is not YAML.
        ManifestTagError: If a value is one its YAML tag does not take.
    """
    import yaml

    from tai42_kit.utils.data.env_marker_resolution import resolve_markers

    try:
        parsed = resolve_markers(text, os.environ)
    except yaml.YAMLError:
        raise
    except Exception as exc:
        raise ManifestTagError(exc) from None
    return {} if parsed is None else parsed


def _comment_tokens(slot: object) -> list[CommentToken]:
    """The comment tokens held in one comment slot, however deeply its lists nest."""
    if isinstance(slot, CommentToken):
        return [slot]
    if isinstance(slot, list):
        return [token for item in slot for token in _comment_tokens(item)]
    return []


def _reset_written_marks(document: CommentedMap) -> None:
    """Clear the written mark on every comment token in *document*.

    The emitter skips a comment token marked as written, and the mark stays on the token
    after the dump. Before it emits, the representer clears the marks it passes on to
    the emitter, but not the comment a mapping key holds for its value (a blank line
    between a key and its block sequence). When that comment and the sequence's own one
    are separate tokens, a later dump leaves the key's comment out and puts the sequence
    on the key's line as invalid YAML. Clearing every mark first makes each dump write
    every comment once.

    The walk descends through plain dicts and lists too (a caller may wrap round-trip
    nodes in them) and through the source mappings a ``<<`` merge key reads from, which
    a deep copy holds apart from the rest of the document.
    """
    seen: set[int] = set()
    pending: list[object] = [document]
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, CommentedBase):
            comments = node.ca
            for token in _comment_tokens([comments.comment, list(comments.items.values()), comments.end]):
                token.reset()
        if isinstance(node, dict):
            pending.extend(node.values())
            pending.extend(getattr(node, merge_attrib, []))
        elif isinstance(node, list):
            pending.extend(node)


def dump_manifest(document: CommentedMap) -> str:
    """Serialize a round-trip manifest document back to a YAML string.

    Comments, ordering, and formatting are preserved, and ``"!ENV <expr>"`` marker
    strings are emitted as genuine ``!ENV`` tags (the inverse of
    :func:`load_manifest`). The same document dumps to the same text every time.
    """
    _reset_written_marks(document)
    stream = StringIO()
    _make_yaml().dump(document, stream)
    return stream.getvalue()


# ---------------------------------------------------------------------------
# Parse once per text
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ParsedManifest:
    """One manifest text and the document :func:`load_manifest` parsed from it."""

    text: str
    document: CommentedMap


class ManifestParseCache:
    """Serve the parsed document of a manifest text, parsing each distinct text once.

    A store's read hands every text it reads to :meth:`load`; a text equal to the last
    one parsed is served the SAME document, so the document is shared by every reader of
    that text and is read-only to them. The key is the text itself, so any change to the
    stored content, by whatever writer, is a new parse. Only the last text is kept.
    """

    def __init__(self) -> None:
        """Start with nothing parsed."""
        self._last: _ParsedManifest | None = None

    def load(self, text: str) -> CommentedMap:
        """The document parsed from ``text``, as :func:`load_manifest` parses it; raises as it does."""
        last = self._last
        if last is not None and last.text == text:
            return last.document
        document = load_manifest(text)
        # One attribute assignment: a concurrent reader sees the old or the new pair, never a mix.
        self._last = _ParsedManifest(text, document)
        return document


# ---------------------------------------------------------------------------
# Merge + dump helper
# ---------------------------------------------------------------------------


def merge_and_dump_manifest(defaults: dict, current: CommentedMap, manifest: dict) -> str:
    """Merge into the round-trip *current* document in place and dump it.

    ``defaults`` backfills only keys missing from *current*; ``manifest`` values
    win. The resulting top-level mapping is value-identical to the shallow merge
    ``{**defaults, **current, **manifest}``, but the updates are applied in place
    on *current* so untouched keys keep their comments and ordering.

    Args:
        defaults: Base/template manifest values (backfill missing keys only).
        current: The round-trip document to update in place.
        manifest: New values to apply on top (these win).

    Returns:
        The dumped YAML string with ``!ENV`` tags preserved.
    """
    for key, value in defaults.items():
        if key not in current:
            current[key] = value
    for key, value in manifest.items():
        current[key] = value
    return dump_manifest(current)
