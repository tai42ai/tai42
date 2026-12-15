"""The redaction of the kept store: each secret value the engine placed, replaced in Claude Code's own files.

The values wait in the record ``placed-values`` of the engine's home, one JSON string per line. The record
stands exactly while a rewrite of the store is owed, so a life that ends without one leaves the next what it
needs. Claude Code must not be running while its store is rewritten.
"""

from __future__ import annotations

import json
import os
import re
import stat
import string
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from .conversation_files import CLAUDE_CODE_DIRECTORY
from .error_codes import ErrorCode
from .file_replacement import discard_sibling, replace_file, sibling_path
from .placed_values import PLACED_VALUES_FILE

_MARKER: Final = b"[REDACTED]"
_REDACTING_SUFFIX: Final = ".redacting"
_RECORD_SIBLING_SUFFIX: Final = ".new"

_PRIVATE_KEY: Final = re.compile("-----BEGIN PRIVATE KEY-----(.*?)-----END PRIVATE KEY-----", re.DOTALL)
#: Up to its padding.
_PRIVATE_KEY_LINE: Final = re.compile("^[A-Za-z0-9+/]+", re.MULTILINE)
_SHORT_ESCAPES: Final = {'"': '"', "\\": "\\", "/": "/", "\b": "b", "\f": "f", "\n": "n", "\r": "r", "\t": "t"}
#: What may follow a backslash in an escape: a character among them right after one is no character of its own.
_ESCAPE_LETTERS: Final = "".join(_SHORT_ESCAPES.values()) + "u"
#: At any depth of quoting: each one adds backslashes.
_JSON_ESCAPE: Final = re.compile(rf"\\+([{re.escape(''.join(_SHORT_ESCAPES.values()))}]|u[0-9A-Fa-f]{{4}})")
#: What every JSON writer escapes inside a string.
_ALWAYS_ESCAPED: Final = frozenset('"\\' + "".join(map(chr, range(0x20))))
_LAST_SINGLE_UNIT: Final = 0xFFFF
_HIGH_SURROGATE: Final = 0xD800
_LOW_SURROGATE: Final = 0xDC00


class RedactionFailed(Exception):  # noqa: N818 - the word of the code it carries
    """A file could not be redacted, or the record not be read or written; the text names the cause and the file."""

    def __init__(self, cause: Exception, path: Path) -> None:
        """Build the text from what failed and the file it failed at."""
        self.code = ErrorCode.TRANSCRIPT_REDACTION_FAILED
        self.message = f"{type(cause).__name__}: {cause} at {path}"
        super().__init__(self.message)


def record_placed_values(engine_home: Path, names_to_values: Mapping[str, str]) -> None:
    """Add the secret values the engine places to the record of ``engine_home``; an empty one is none.

    Raises:
        RedactionFailed: the record could not be read or written.
    """
    recorded = read_placed_values(engine_home)
    values = recorded | {value for value in names_to_values.values() if value}
    if values == recorded:
        return
    record = engine_home / PLACED_VALUES_FILE
    lines = "".join(f"{json.dumps(value)}\n" for value in sorted(values))
    with _failing_at(record):
        replace_file(record, lines.encode(), sibling_suffix=_RECORD_SIBLING_SUFFIX, mode=0o600)


def read_placed_values(engine_home: Path) -> frozenset[str]:
    """The values the record of ``engine_home`` holds; none where no rewrite is owed.

    Raises:
        RedactionFailed: the record could not be read, or holds what is no JSON string.
    """
    record = engine_home / PLACED_VALUES_FILE
    with _failing_at(record):
        try:
            lines = record.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return frozenset()
        return frozenset(_read_value(line) for line in lines)


def redact_owed(engine_home: Path, home: Path) -> None:
    """Rewrite the store under ``home`` where the record of ``engine_home`` owes it, then remove the record.

    A write of the record that failed or was killed may have left values in its sibling, which goes with it.

    Raises:
        RedactionFailed: the store was not redacted whole, the record standing; or the record or its sibling
            was not removed.
    """
    values = read_placed_values(engine_home)
    if values:
        redact_store(home, values)
    record = engine_home / PLACED_VALUES_FILE
    with _failing_at(record):
        record.unlink(missing_ok=True)
    with _failing_at(sibling_path(record, sibling_suffix=_RECORD_SIBLING_SUFFIX)):
        discard_sibling(record, sibling_suffix=_RECORD_SIBLING_SUFFIX)


def redact_store(home: Path, values: Collection[str]) -> None:
    """Redact every regular file of Claude Code's directory under ``home``, up to the first failure.

    Raises:
        RedactionFailed: a directory could not be listed, or a file not be redacted.
    """
    store = home / CLAUDE_CODE_DIRECTORY
    search = _value_search(values)

    def fail(error: OSError) -> None:
        # No directory yet: Claude Code has kept nothing.
        if not (isinstance(error, FileNotFoundError) and Path(error.filename) == store):
            raise RedactionFailed(error, Path(error.filename)) from error

    for directory, _, names in os.walk(store, onerror=fail):
        # A rewrite killed before its rename left its sibling, which the file's own rewrite renames away:
        # the sibling is read before the file.
        for name in sorted(names, key=lambda name: not name.endswith(_REDACTING_SUFFIX)):
            path = Path(directory, name)
            with _failing_at(path):
                regular = stat.S_ISREG(path.lstat().st_mode)
            if regular:
                _redact_file_with(path, search)


def redact_file(path: Path, values: Collection[str]) -> None:
    """Replace every value in a file, which is whole at every moment.

    Raises:
        RedactionFailed: the file could not be read or replaced; it is whole, as it was or redacted.
    """
    _redact_file_with(path, _value_search(values))


def _value_search(values: Collection[str]) -> re.Pattern[bytes]:
    """One search, over a file's bytes, for each whole value and each line of a private key one holds.

    Each is found as written, or inside a JSON string at any depth of quoting, each character raw or under
    any escape a JSON writer gives it; the longest first, so a value that holds another is replaced whole.
    """
    texts = {text for value in values if value for text in (value, *private_key_lines(value))}
    patterns = [pattern for text in sorted(texts, key=len, reverse=True) for pattern in _text_patterns(text)]
    # A search for nothing matches nowhere.
    return re.compile(b"|".join(patterns) or rb"(?!)")


def private_key_lines(value: str) -> frozenset[str]:
    """Each line of a private key the value holds, as the key itself reads, however often JSON has quoted it.

    A key's line stands whole where a tool shows the key's file in part, with its lines numbered, or quoted again.
    """
    read = _JSON_ESCAPE.sub(lambda escape: json.loads(f'"\\{escape[1]}"'), value)
    return frozenset(line for key in _PRIVATE_KEY.findall(read) for line in _PRIVATE_KEY_LINE.findall(key))


def _redact_file_with(path: Path, search: re.Pattern[bytes]) -> None:
    with _failing_at(path):
        content = path.read_bytes()
        redacted = search.sub(_MARKER, content)
        if redacted != content:
            mode = stat.S_IMODE(path.stat().st_mode)
            replace_file(path, redacted, sibling_suffix=_REDACTING_SUFFIX, mode=mode)


def _text_patterns(text: str) -> tuple[bytes, ...]:
    """The text as a JSON string, its first character escaped or raw, and as written where that differs.

    Each pattern starts with the byte it takes first, so that the search skips to where one may start; what may
    not precede that byte is looked behind it for.
    """
    # The last backslashes are only looked for: their run may go on into the escape of what follows.
    body = text.rstrip("\\") or text
    rest = b"".join(_json_character(character) for character in body[1:])
    rest += rb"(?=\\)" if body != text else b""
    patterns = [_escaped_forms(body[0], at_start=True) + rest]
    if body[0] not in _ALWAYS_ESCAPED:
        patterns.append(re.escape(body[0].encode()) + _start_guard(body[0]) + rest)
    if any(character in _ALWAYS_ESCAPED for character in text) and (written := _written_pattern(text)):
        patterns.append(written)
    return tuple(patterns)


def _written_pattern(text: str) -> bytes | None:
    """The text's bytes; quotes at either end and backslashes at its end are only looked for.

    There a quote may be a JSON string's own, and a backslash the start of an escape; a text of those and
    spaces alone is not searched for as written.
    """
    tail = text[len(text.rstrip('"\\')) :]
    core = text[: len(text) - len(tail)]
    head = core[: len(core) - len(core.lstrip('"'))]
    core = core[len(head) :]
    if not core.strip(' "\\'):
        return None
    pattern = re.escape(core[0].encode()) + _start_guard(core[0]) + re.escape(core[1:].encode())
    if head:
        pattern = rb"(?<=%s)" % re.escape(head.encode()) + pattern
    if tail:
        pattern += rb"(?=%s)" % re.escape(tail.encode())
    return pattern


def _start_guard(character: str) -> bytes:
    """What may not precede the raw first character: the backslash, or the escape, it would be part of."""
    first = re.escape(character.encode())
    guard = rb"(?<!\\%s)" % first if character in _ESCAPE_LETTERS else b""
    if character in string.hexdigits:
        guard += b"".join(rb"(?<!\\u%s%s)" % (b"[0-9A-Fa-f]" * digits, first) for digits in range(4))
    return guard


def _json_character(character: str) -> bytes:
    """The character inside a JSON string: raw or escaped, or escaped alone where every JSON writer escapes it."""
    escaped = _escaped_forms(character, at_start=False)
    return escaped if character in _ALWAYS_ESCAPED else rb"(?:%s|%s)" % (re.escape(character.encode()), escaped)


def _escaped_forms(character: str, *, at_start: bool) -> bytes:
    """The character's escapes with their backslashes, of which each quoting adds more.

    At a text's start the run is entered at its first backslash alone: entered at each, a long run takes time
    that grows with its square.
    """
    run = rb"\\(?<!\\\\)" if at_start else rb"\\"
    code = ord(character)
    if code > _LAST_SINGLE_UNIT:
        # Past the 16-bit codes a JSON escape is the character's UTF-16 surrogate pair.
        code -= _LAST_SINGLE_UNIT + 1
        units = (_HIGH_SURROGATE + (code >> 10), _LOW_SURROGATE + (code & 0x3FF))
    else:
        units = (code,)
    forms = [run + rb"\\*" + rb"\\+".join(rb"u(?i:%04x)" % unit for unit in units)]
    if (short := _SHORT_ESCAPES.get(character)) is not None:
        # A quote is escaped again by each quoting, so its run is odd; a letter is not.
        forms.append(run + (rb"(?:\\\\)*" if character == '"' else rb"\\*") + re.escape(short.encode()))
    return rb"(?:%s)" % b"|".join(forms)


def _read_value(line: str) -> str:
    value = json.loads(line)
    if not isinstance(value, str):
        raise ValueError("a line is no JSON string")  # noqa: TRY004 - a malformed line, as one that does not parse
    return value


@contextmanager
def _failing_at(path: Path) -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError) as error:
        raise RedactionFailed(error, path) from error
