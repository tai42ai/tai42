"""The stored form of a checkpoint thread's name on Redis.

The store finds a thread through a search index that splits a name at a comma, folds its case, trims its
blanks and holds at most :data:`MAX_STORED_NAME_BYTES` of it. So a name is stored percent-encoded: the
lowercase ASCII letters, the digits and ``.``, ``_``, ``-`` as they are, every other byte of its UTF-8
text as ``%`` and two lowercase hex digits.
"""

from __future__ import annotations

import re
from typing import Any, Final
from urllib.parse import unquote

from tai42_contract.byte_text import byte_count_text
from tai42_contract.errors import ErrorKind

#: The longest indexed text the search index finds again, in bytes.
MAX_STORED_NAME_BYTES: Final = 4096

_ENCODED_BYTE: Final = re.compile(rb"[^a-z0-9._-]")


class CheckpointThreadNameError(ValueError):
    """A checkpoint thread's name is too long for the Redis store to find again."""

    __tai_error_kind__ = ErrorKind.BAD_INPUT


def encode_thread_name(name: Any) -> str:
    """The stored form of ``name``, whatever its length; a name that is no text is stored as its text."""
    return _ENCODED_BYTE.sub(lambda byte: b"%%%02x" % byte[0][0], str(name).encode()).decode()


def encode_thread_name_for_write(name: Any) -> str:
    """The stored form of ``name``; over the limit it raises :class:`CheckpointThreadNameError`."""
    stored = encode_thread_name(name)
    if len(stored) > MAX_STORED_NAME_BYTES:
        raise CheckpointThreadNameError(
            f"the thread's name takes {byte_count_text(len(stored))} as the redis checkpoint store keeps it, "
            f"over its limit of {byte_count_text(MAX_STORED_NAME_BYTES)}"
        )
    return stored


def decode_thread_name(stored: str) -> str:
    """The name whose stored form is ``stored``."""
    return unquote(stored, errors="strict")
