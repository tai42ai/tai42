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
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Final

from .conversation_files import CLAUDE_CODE_DIRECTORY
from .error_codes import ErrorCode
from .file_replacement import discard_sibling, replace_file, sibling_path
from .placed_values import PLACED_VALUES_FILE

_MARKER: Final = "[REDACTED]"
_REDACTING_SUFFIX: Final = ".redacting"
_RECORD_SIBLING_SUFFIX: Final = ".new"

_PRIVATE_KEY: Final = re.compile("-----BEGIN PRIVATE KEY-----(.*?)-----END PRIVATE KEY-----", re.DOTALL)
#: Up to its padding.
_PRIVATE_KEY_LINE: Final = re.compile("^[A-Za-z0-9+/]+", re.MULTILINE)
#: At any depth of quoting: each one adds backslashes.
_JSON_ESCAPE: Final = re.compile(r'\\+(["\\/bfnrt]|u[0-9A-Fa-f]{4})')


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
                redact_file(path, values)


def redact_file(path: Path, values: Collection[str]) -> None:
    """Replace every value in a file, which is whole at every moment; one that is not UTF-8 is no text and stays.

    Raises:
        RedactionFailed: the file could not be read or replaced; it is whole, as it was or redacted.
    """
    with _failing_at(path):
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return
        redacted = text
        # The longest first: a value that holds another is replaced whole.
        for form in sorted({form for value in values for form in redaction_forms(value)}, key=len, reverse=True):
            redacted = redacted.replace(form, _MARKER)
        for line in sorted({line for value in values for line in private_key_lines(value)}, key=len, reverse=True):
            redacted = re.sub(_line_pattern(line), _MARKER, redacted)
        if redacted != text:
            mode = stat.S_IMODE(path.stat().st_mode)
            replace_file(path, redacted.encode("utf-8"), sibling_suffix=_REDACTING_SUFFIX, mode=mode)


def redaction_forms(value: str) -> frozenset[str]:
    """What is searched for a whole value: itself, and its body as a JSON string.

    The body is the one with its non-ASCII raw and the one with it escaped.
    """
    return frozenset({value, json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(value)[1:-1]})


def private_key_lines(value: str) -> frozenset[str]:
    """Each line of a private key the value holds, as the key itself reads, however often JSON has quoted it.

    A key's line stands whole where a tool shows the key's file in part, with its lines numbered, or quoted again.
    """
    read = _JSON_ESCAPE.sub(lambda escape: json.loads(f'"\\{escape[1]}"'), value)
    return frozenset(line for key in _PRIVATE_KEY.findall(read) for line in _PRIVATE_KEY_LINE.findall(key))


def _line_pattern(line: str) -> str:
    # A JSON writer may escape these two characters of a line, and each quoting of its text adds backslashes.
    # A run of them is entered at its first alone: entered at each, a long run takes time that grows with its square.
    return re.sub("[+/]", lambda sign: rf"(?<!\\)(?:\\*[{sign[0]}]|\\+(?i:u{ord(sign[0]):04x}))", line)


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
