"""Which of the records an account's end lists its removal takes."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Protocol


class _Owned(Protocol):
    @property
    def owner(self) -> str: ...


def records_to_remove[R: _Owned](
    owner: str, names: Collection[str], standing: Iterable[tuple[str, R]]
) -> dict[str, R | None]:
    """Each of ``names`` to be gone once ``owner``'s records are removed, with its record, ``None`` where none stands.

    ``standing`` is the kind's records as they stand; one of ``names`` standing as another's is left out.
    """
    records = dict(standing)
    found = {name: records.get(name) for name in names}
    return {name: record for name, record in found.items() if record is None or record.owner == owner}


__all__ = ["records_to_remove"]
