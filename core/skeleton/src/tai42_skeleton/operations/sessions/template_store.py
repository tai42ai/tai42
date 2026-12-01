"""The agent templates' typed view over the versioned-document store (``kind="agent"``).

A version's body is stored as the template gave it: a field it left out is not stored, so a
template with no ``tools`` or no ``network`` stores none. Every stored body read back is parsed
as a created one is. The store's own errors pass through; the operations name them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tai42_contract.sessions import AGENT_TEMPLATE_DOCUMENT_KIND, AgentTemplateBody, AgentTemplateOwnership
from tai42_contract.versioning.models import DocumentRecord, DocumentVersion

from tai42_skeleton.versioning import PostgresVersionedStore, versioned_store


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

    async def save_version(self, name: str, body: AgentTemplateBody) -> DocumentVersion:
        """Add a version and make it the active one."""
        return await self._store.save_version(AGENT_TEMPLATE_DOCUMENT_KIND, name, stored_body(body))

    async def get(self, name: str) -> DocumentRecord:
        """The active record of template ``name``."""
        return await self._store.get(AGENT_TEMPLATE_DOCUMENT_KIND, name)

    async def active(self, name: str) -> tuple[int, AgentTemplateBody]:
        """Template ``name``'s active version and its body, read together."""
        version, raw = await self._store.get_active_version_and_body(AGENT_TEMPLATE_DOCUMENT_KIND, name)
        return version, stored_template_body(raw)

    async def list_newest(self) -> dict[str, tuple[int, AgentTemplateBody]]:
        """Every template's newest version and body, keyed by name, in one read."""
        raw = await self._store.list_newest_version_and_body(AGENT_TEMPLATE_DOCUMENT_KIND)
        return {name: (version, stored_template_body(body)) for name, (version, body) in raw.items()}

    async def ownership(self, name: str) -> AgentTemplateOwnership:
        """Template ``name``'s ownership record."""
        return template_ownership_of(await self.get(name))

    async def list_ownership(self) -> list[tuple[str, AgentTemplateOwnership]]:
        """Every template's name and ownership record, in name order."""
        records = await self._store.list(AGENT_TEMPLATE_DOCUMENT_KIND)
        return sorted(((record.name, template_ownership_of(record)) for record in records), key=lambda pair: pair[0])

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


__all__ = [
    "AgentTemplateStore",
    "agent_template_store",
    "stored_body",
    "stored_template_body",
    "template_ownership_of",
]
