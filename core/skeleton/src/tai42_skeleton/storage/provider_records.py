"""The stored files' records as objects of the storage provider: the prefix of its keys they live under.

The prefix is the platform's in every deployment, whichever store holds the records: no stored
file is written under it.
"""

from __future__ import annotations

from typing import Final

#: The prefix of the storage provider's keys reserved for the stored files' records.
STORED_FILE_RECORDS_PREFIX: Final = ".tai42-stored-file-records/"

__all__ = ["STORED_FILE_RECORDS_PREFIX"]
