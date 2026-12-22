"""A regex job whose catastrophic backtracking holds the interpreter lock for the whole match."""

from __future__ import annotations

GIL_HOLDING_PATTERN = r"(a+)+$"
# A subject the match never ends on in a test's life, and one it ends on in milliseconds.
ENDLESS_SUBJECT = "a" * 64 + "b"
BRIEF_SUBJECT = "a" * 16 + "b"
