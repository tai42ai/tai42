"""The connector-secret log rule, registered with the kit's record redaction.

Managed calls put secrets into the request struct: the OAuth access token via
the JSON-RPC ``_meta`` field (stdio) or an ``Authorization`` header (http), and a
no-auth connection's client config into the ``headers`` (http) or ``env`` (stdio)
of the transport config. A server that runs in its owner's session gets the owner's
connections and variables as two objects in ``_meta``. No local logger surfaces these
under normal config, but a DEBUG bump of ``mcp.shared.session``, a future fastmcp
release, or a wrapper layer could.

:func:`register_connector_log_redaction` registers this module's rule — mask the
``_meta`` token value and every value inside a logged object under one of
``_OBJECT_KEYS`` — with the kit's record factory
(``tai42_kit.logging.register_record_redactor``); the app and the CLI entrypoints
install that factory at their scope (``tai42_kit.logging.install_record_redaction``).
:func:`follow_connector_meta_token_key` registers it again on every settings reset, so
the rule follows the key the current env names.
"""

from __future__ import annotations

import re

from tai42_kit.logging import register_record_redactor

from tai42_skeleton.connectors.command_server.meta_keys import OWNER_CONNECTIONS_KEY, OWNER_VARIABLES_KEY
from tai42_skeleton.connectors.settings import ConnectorAdapterSettings, connector_adapter_settings

_REDACTION = "**********"

# The keys whose object holds a secret in each of its values.
_OBJECT_KEYS = ("headers", "env", OWNER_CONNECTIONS_KEY, OWNER_VARIABLES_KEY)

# Substring markers of a logged object, its key quoted as JSON or python repr quotes it.
_OBJECT_MARKERS = tuple(f"{quote}{key}{quote}" for key in _OBJECT_KEYS for quote in "\"'")

# Start of such an object. The matching close brace is found by a quote-aware balanced
# scan, NOT a brace-free char class — a client secret value can legitimately contain
# ``{`` or ``}``, which would otherwise truncate the object body and leak the rest.
_OBJECT_START_RE = re.compile(rf"(?:{'|'.join(map(re.escape, _OBJECT_MARKERS))})\s*:\s*\{{")

_KEY_COLON_RE = re.compile(r"\s*:\s*")


def _build_redactor_regex(meta_key: str) -> re.Pattern[str]:
    # ``head`` runs through the value's opening quote; ``value`` runs to the matching
    # quote, or to the end of a text cut before it. An empty value has nothing to mask
    # and does not match.
    return re.compile(
        rf"""(?P<head>["']?{re.escape(meta_key)}["']?\s*:\s*(?P<quote>["']))"""
        r"""(?P<value>(?:[^"'\\]+|\\.|(?!(?P=quote)).)+)""",
        re.DOTALL,
    )


def _read_string(text: str, i: int) -> int:
    r"""Index just past the closing quote of the string starting at ``text[i]`` (a quote char).

    Honours ``\\`` escapes; ``len(text)`` if unterminated.
    """
    quote = text[i]
    j = i + 1
    while j < len(text):
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        if ch == quote:
            return j + 1
        j += 1
    return len(text)


def _find_object_end(text: str, open_brace: int) -> int:
    """Index of the ``}`` matching the ``{`` at ``open_brace``, skipping braces inside quoted strings.

    Returns ``len(text)`` if unterminated.
    """
    depth = 0
    i = open_brace
    while i < len(text):
        ch = text[i]
        if ch in "\"'":
            i = _read_string(text, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(text)


def _skip_value(text: str, i: int) -> int:
    """Index of the ``,`` that ends the value starting at ``text[i]``, or ``len(text)``.

    A comma inside a quoted string or an open bracket is the value's own. A closing bracket
    that opens nowhere is the value's text too, so any shape is consumed whole.
    """
    depth = 0
    while i < len(text):
        ch = text[i]
        if ch in "\"'":
            i = _read_string(text, i)
            continue
        if ch in "[{(":
            depth += 1
        elif ch in "]})":
            depth = max(depth - 1, 0)
        elif ch == "," and depth == 0:
            return i
        i += 1
    return len(text)


def _mask_object_body(body: str) -> str:
    """Mask every value in a flat/nested ``key: value`` object body.

    A key is a quoted string with a colon after it and is kept; its value (any shape) is
    replaced with the redaction, as is an item that has no such key.
    """
    out: list[str] = []
    i = 0
    while i < len(body):
        if body[i] in " \t\r\n,":
            out.append(body[i])
            i += 1
            continue
        if body[i] in "\"'":
            colon = _KEY_COLON_RE.match(body, _read_string(body, i))
            if colon is not None:
                out.append(body[i : colon.end()])
                i = colon.end()
        out.append(f'"{_REDACTION}"')
        i = _skip_value(body, i)
    return "".join(out)


def _mask_objects(msg: str) -> str:
    """Mask every value inside any object ``msg`` holds under one of ``_OBJECT_KEYS``."""
    out: list[str] = []
    pos = 0
    while (start := _OBJECT_START_RE.search(msg, pos)) is not None:
        end = _find_object_end(msg, start.end() - 1)
        out += (msg[pos : start.end()], _mask_object_body(msg[start.end() : end]))
        pos = end
    out.append(msg[pos:])
    return "".join(out)


def _redact_text(text: str, meta_key: str, pattern: re.Pattern[str]) -> str:
    """Mask the meta token value and every value of a secret-holding object present in ``text``."""
    if meta_key in text:
        text = pattern.sub(rf"\g<head>{_REDACTION}", text)
    if any(marker in text for marker in _OBJECT_MARKERS):
        text = _mask_objects(text)
    return text


def register_connector_log_redaction(meta_key: str | None = None) -> None:
    """Register the connector-secret rule with the kit's record redaction (replaces by name).

    Args:
        meta_key: The connector-meta token key to redact; defaults to the configured
            key. A malformed key fails loudly here, at registration, never by
            silently passing tokens at log time.
    """
    key = meta_key if meta_key is not None else connector_adapter_settings().meta_token_key
    pattern = _build_redactor_regex(key)
    register_record_redactor(
        "connector-secrets",
        markers=(key, *_OBJECT_MARKERS),
        redact=lambda text: _redact_text(text, key, pattern),
    )


def follow_connector_meta_token_key() -> None:
    """Register the connector-secret rule again on the key the current env names; a settings-reset hook.

    Every env apply resets the settings (the boot env bridge, a reload's build, a discarded
    build's restore), so from each reset on the rule masks the key the connectors write tokens
    under. The key is read from a fresh ``ConnectorAdapterSettings``, never the cached accessor:
    an instance cached here is built before a reload build's settings mark and so carries the
    epoch the build replaces. A malformed key raises here, failing the env apply that named it.
    """
    register_connector_log_redaction(ConnectorAdapterSettings().meta_token_key)
