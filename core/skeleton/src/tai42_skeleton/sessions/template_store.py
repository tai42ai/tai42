"""The agent templates' typed view over the versioned-document store (``kind="agent"``).

A version's body is stored as the template gave it: a field it left out is not stored, so a
template with no ``tools`` or no ``sandbox_profile`` stores none. Every stored body read back is parsed
as a created one is. The store's own errors pass through; the operations name them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from typing import Any

from pydantic import ValidationError
from tai42_contract.sessions import AGENT_TEMPLATE_DOCUMENT_KIND, AgentTemplateBody, AgentTemplateOwnership
from tai42_contract.versioning.models import ActiveVersion, DocumentRecord, DocumentVersion
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.media_formats.lines import check_lines
from tai42_skeleton.versioning.restore_checks import (
    BodyReader,
    RestoreChecker,
    register_body_reader,
    register_restore_check,
)
from tai42_skeleton.versioning.store import PostgresVersionedStore, versioned_store


def stored_template_body(raw: dict[str, Any]) -> AgentTemplateBody:
    """A stored version's body, parsed as a created one is; one that does not parse raises."""
    return AgentTemplateBody.model_validate(raw)


def stored_body(body: AgentTemplateBody) -> dict[str, Any]:
    """The body a version stores: the fields the template gave, none it left out."""
    return body.model_dump(mode="json", exclude_none=True)


def template_ownership_of(record: DocumentRecord) -> AgentTemplateOwnership:
    """The ownership record a stored template carries; one with none, or one that does not parse, raises."""
    if record.ownership is None:
        raise ValueError(f"stored agent {record.name!r} carries no ownership record")
    return AgentTemplateOwnership.model_validate(record.ownership)


class AgentTemplateStore:
    """The templates over one versioned store; every method raises the store's error on a missing target."""

    def __init__(self, store: PostgresVersionedStore) -> None:
        """Wrap the concrete versioned store."""
        self._store = store

    async def create(self, name: str, body: AgentTemplateBody, ownership: AgentTemplateOwnership) -> DocumentRecord:
        """Create version 1 of template ``name``, owned as ``ownership`` says."""
        return await self._store.create(
            AGENT_TEMPLATE_DOCUMENT_KIND, name, stored_body(body), ownership=ownership.model_dump(mode="json")
        )

    async def save_version(
        self, name: str, body: AgentTemplateBody, *, checked: ActiveVersion[AgentTemplateBody] | None = None
    ) -> DocumentVersion:
        """Add a version and make it the active one.

        Given ``checked``, nothing is written where that record's version is no longer the active one.
        """
        return await self._store.save_version(AGENT_TEMPLATE_DOCUMENT_KIND, name, stored_body(body), checked=checked)

    async def get(self, name: str) -> DocumentRecord:
        """The active record of template ``name``."""
        return await self._store.get(AGENT_TEMPLATE_DOCUMENT_KIND, name)

    async def active(self, name: str) -> tuple[int, AgentTemplateBody]:
        """Template ``name``'s active version and its body, read together."""
        active = await self.active_version(name)
        return active.version, active.body

    async def active_version(self, name: str) -> ActiveVersion[AgentTemplateBody]:
        """Template ``name``'s active version as one read finds it, for a save held to it."""
        active = await self._store.get_active_version_and_body(AGENT_TEMPLATE_DOCUMENT_KIND, name)
        return ActiveVersion(record_id=active.record_id, version=active.version, body=stored_template_body(active.body))

    async def list_active(self) -> dict[str, tuple[int, AgentTemplateBody]]:
        """Every template's active version and body, keyed by name, in one read."""
        raw = await self._store.list_active_version_and_body(AGENT_TEMPLATE_DOCUMENT_KIND)
        return {name: (active.version, stored_template_body(active.body)) for name, active in raw.items()}

    async def ownership(self, name: str) -> AgentTemplateOwnership:
        """Template ``name``'s ownership record."""
        return template_ownership_of(await self.get(name))

    async def list_ownership(self) -> list[tuple[str, AgentTemplateOwnership]]:
        """Every template's name and ownership record, in name order."""
        records = await self._store.list(AGENT_TEMPLATE_DOCUMENT_KIND)
        return sorted(((record.name, template_ownership_of(record)) for record in records), key=lambda pair: pair[0])

    async def ownership_named(self, names: Collection[str]) -> list[tuple[str, AgentTemplateOwnership]]:
        """The name and ownership record of each template among ``names``; a name no template holds is absent."""
        records = await self._store.list_named(AGENT_TEMPLATE_DOCUMENT_KIND, sorted(set(names)))
        return [(record.name, template_ownership_of(record)) for record in records]

    async def count_owned(self, owners: Sequence[str]) -> int:
        """How many templates ``owners`` own, one per template whatever its versions."""
        return await self._store.count_owned(AGENT_TEMPLATE_DOCUMENT_KIND, owners)

    async def set_ownership(self, name: str, ownership: AgentTemplateOwnership) -> None:
        """Replace template ``name``'s ownership record."""
        await self._store.set_ownership(AGENT_TEMPLATE_DOCUMENT_KIND, name, ownership.model_dump(mode="json"))

    async def versions(self, name: str) -> list[DocumentVersion]:
        """Template ``name``'s version history."""
        return await self._store.list_versions(AGENT_TEMPLATE_DOCUMENT_KIND, name)

    async def version(self, name: str, version: int) -> DocumentVersion:
        """One version of template ``name``."""
        return await self._store.get_version(AGENT_TEMPLATE_DOCUMENT_KIND, name, version)

    async def deleted_version_body(self, name: str, version: int) -> dict[str, Any]:
        """The stored body of ``version`` of the newest deleted template ``name`` that has it."""
        return await self._store.get_deleted_version_body(AGENT_TEMPLATE_DOCUMENT_KIND, name, version)

    async def rollback(self, name: str, version: int) -> DocumentRecord:
        """Make the existing ``version`` the active one; no copy is made."""
        return await self._store.rollback(AGENT_TEMPLATE_DOCUMENT_KIND, name, version)

    async def rename(self, name: str, new_name: str) -> DocumentRecord:
        """Re-key template ``name`` to ``new_name``, its versions and tags moving with it."""
        return await self._store.rename(AGENT_TEMPLATE_DOCUMENT_KIND, name, new_name)

    async def soft_delete(self, name: str) -> None:
        """Delete template ``name``, its version history kept."""
        await self._store.soft_delete(AGENT_TEMPLATE_DOCUMENT_KIND, name)

    async def set_version_tags(self, name: str, version: int, tags: list[str]) -> None:
        """Replace one version's tags."""
        await self._store.set_version_tags(AGENT_TEMPLATE_DOCUMENT_KIND, name, version, tags)


def agent_template_store() -> AgentTemplateStore:
    """The templates' view over the active versioned-document store."""
    return AgentTemplateStore(versioned_store())


async def _check_restored(record: DocumentRecord, body: dict[str, Any]) -> None:
    """One template document's restore check: the store reads its ownership record, and its lines pass their check.

    An ownership the model refuses raises ``ValueError`` naming each refusal, quoting no value; lines whose
    form is wrong raise the check's own.
    """
    try:
        template_ownership_of(record)
    except ValidationError as exc:
        raise ValueError(refusals_text(AgentTemplateOwnership, exc)) from exc
    check_lines(stored_template_body(body).conversions)


@asynccontextmanager
async def _open_restore_check() -> AsyncIterator[RestoreChecker]:
    yield _check_restored


register_body_reader(AGENT_TEMPLATE_DOCUMENT_KIND, BodyReader(AgentTemplateBody, stored_template_body))
register_restore_check(AGENT_TEMPLATE_DOCUMENT_KIND, _open_restore_check)


__all__ = [
    "AgentTemplateStore",
    "agent_template_store",
    "stored_body",
    "stored_template_body",
    "template_ownership_of",
]
