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
from .text_search import TextSearch, undo_json_escapes

#: The file Claude Code keeps beside its directory.
_CLAUDE_CODE_FILE: Final = f"{CLAUDE_CODE_DIRECTORY}.json"
_MARKER: Final = b"[REDACTED]"
_REDACTING_SUFFIX: Final = ".redacting"
_RECORD_SIBLING_SUFFIX: Final = ".new"

_PRIVATE_KEY: Final = re.compile("-----BEGIN PRIVATE KEY-----(.*?)-----END PRIVATE KEY-----", re.DOTALL)
#: Up to its padding.
_PRIVATE_KEY_LINE: Final = re.compile("^[A-Za-z0-9+/]+", re.MULTILINE)


class RedactionFailed(Exception):  # noqa: N818 - the fatal frame shows this name to a person as the engine's end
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
    """Redact every regular file Claude Code keeps under ``home``, in its directory and beside it, to the first failure.

    Raises:
        RedactionFailed: a directory could not be listed, or a file not be redacted.
    """
    store = home / CLAUDE_CODE_DIRECTORY
    search = _text_search(values)

    def fail(error: OSError) -> None:
        # No directory yet: Claude Code has kept nothing.
        if not (isinstance(error, FileNotFoundError) and Path(error.filename) == store):
            raise RedactionFailed(error, Path(error.filename)) from error

    for directory, _, names in os.walk(store, onerror=fail):
        # A rewrite killed before its rename left its sibling, which the file's own rewrite renames away:
        # the sibling is read before the file.
        for name in sorted(names, key=lambda name: not name.endswith(_REDACTING_SUFFIX)):
            _redact_regular_file(Path(directory, name), search)
    beside = home / _CLAUDE_CODE_FILE
    for path in (sibling_path(beside, sibling_suffix=_REDACTING_SUFFIX), beside):
        with _failing_at(path):
            is_there = path.exists(follow_symlinks=False)
        if is_there:
            _redact_regular_file(path, search)


def redact_content(content: bytes, values: Collection[str]) -> bytes:
    """``content`` with every value replaced, as in a file's bytes."""
    return _text_search(values).replace(content, _MARKER)


def _text_search(values: Collection[str]) -> TextSearch:
    """One search, over a file's bytes, for each whole value and each line of a private key one holds."""
    return TextSearch({text for value in values if value for text in (value, *private_key_lines(value))})


def private_key_lines(value: str) -> frozenset[str]:
    """Each line of a private key the value holds, as the key itself reads, however often JSON has quoted it.

    A key's line stands whole where a tool shows the key's file in part, with its lines numbered, or quoted again.
    """
    read = undo_json_escapes(value)
    return frozenset(line for key in _PRIVATE_KEY.findall(read) for line in _PRIVATE_KEY_LINE.findall(key))


def _redact_regular_file(path: Path, search: TextSearch) -> None:
    with _failing_at(path):
        if not stat.S_ISREG(path.lstat().st_mode):
            return
        content = path.read_bytes()
        redacted = search.replace(content, _MARKER)
        if redacted != content:
            mode = stat.S_IMODE(path.stat().st_mode)
            replace_file(path, redacted, sibling_suffix=_REDACTING_SUFFIX, mode=mode)


def _read_value(line: str) -> str:
    value = json.loads(line)
    if not isinstance(value, str):
        raise ValueError("a line is no JSON string")  # noqa: TRY004 - malformed like a line that does not parse
    return value


@contextmanager
def _failing_at(path: Path) -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError) as error:
        raise RedactionFailed(error, path) from error
