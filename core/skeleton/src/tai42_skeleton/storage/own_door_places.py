"""The places of the store that their own doors alone write, and those that hold the platform's own objects."""

from __future__ import annotations

from typing import Final, NamedTuple

from tai42_contract.storage import directory_prefix

__all__ = ["JQ_LIBRARY_PLACE", "PLATFORM_PLACES", "PUBLICATIONS_PLACE", "OwnDoorPlace"]


class OwnDoorPlace(NamedTuple):
    """A place of the store that its own doors alone write."""

    directory: str
    name: str
    doors: str

    def holds(self, key: str) -> bool:
        """Whether ``key`` is the place's directory or a key under it."""
        return key == self.directory or key.startswith(directory_prefix(self.directory))

    def refusal(self, key: str) -> str:
        """The refusal of a write of ``key``, a key the place :meth:`holds`, through any other door."""
        return f"'{key}' is under {self.name} '{self.directory}', which is written only through {self.doors}"


JQ_LIBRARY_PLACE: Final = OwnDoorPlace(
    "jq-library",
    "the jq library's place",
    (
        "PUT /api/jq-library/files, PUT /api/state-templates/{name}, DELETE /api/state-templates/{name}"
        " and the jq_library section of POST /api/backup/import"
    ),
)
"""Where the jq library's files live: the platform's own objects, so no stored file is written on or under it."""

PUBLICATIONS_PLACE: Final = OwnDoorPlace(
    "publications",
    "the publications' place",
    ("POST /api/publications/{name}/versions, DELETE /api/publications/{name} and POST /api/backup/publication-files"),
)
"""Where the published versions' bytes live: the platform's own objects, so no stored file is written on or under it."""

PLATFORM_PLACES: Final = (JQ_LIBRARY_PLACE, PUBLICATIONS_PLACE)
"""Every place of the platform's own objects."""
