"""The page kinds a deployment has: each registered by the import of its plugin's module.

An epoch build registers into a staged generation promoted with every other per-generation global,
so a kind whose plugin the build no longer imports leaves with the generation it replaces; the
serving reads are the committed one's.
"""

from __future__ import annotations

from typing import Final

from tai42_contract.publications import PublishedPageKind
from tai42_kit.registry import StagedGeneration

from tai42_skeleton.publications.bodies import APP_KIND

#: The kinds the platform serves itself; no page kind takes one of these names.
PLATFORM_KINDS: Final = ("files", APP_KIND)

_GENERATION: StagedGeneration[dict[str, PublishedPageKind]] = StagedGeneration(dict)


def register_page_kind(kind: PublishedPageKind) -> None:
    """Register ``kind`` in the write-target generation.

    Raises ``ValueError`` for a name of the platform's own kinds and for one already registered.
    """
    if kind.name in PLATFORM_KINDS:
        raise ValueError(f"page kind {kind.name}: the name is the platform's own kind")
    target = _GENERATION.write_target()
    if kind.name in target:
        raise ValueError(f"page kind {kind.name} is already registered")
    target[kind.name] = kind


def page_kind(name: str) -> PublishedPageKind | None:
    """The committed page kind ``name``, or ``None`` where no plugin registers it."""
    return _GENERATION.committed().get(name)


def installed_page_kinds() -> list[PublishedPageKind]:
    """Every committed page kind, in name order."""
    committed = _GENERATION.committed()
    return [committed[name] for name in sorted(committed)]


def reset_page_kind_registry() -> None:
    """Clear the write-target generation before a pass re-imports the manifest's modules."""
    _GENERATION.write_target().clear()


def begin_staging() -> None:
    """Open a fresh staged generation the epoch build registers into."""
    _GENERATION.begin()


def commit_staging() -> None:
    """Promote the staged generation in one reference assignment; a no-op when none is open."""
    _GENERATION.commit()


def abort_staging() -> None:
    """Drop the staged generation on a failed build; a no-op when none is open."""
    _GENERATION.abort()


__all__ = [
    "PLATFORM_KINDS",
    "abort_staging",
    "begin_staging",
    "commit_staging",
    "installed_page_kinds",
    "page_kind",
    "register_page_kind",
    "reset_page_kind_registry",
]
