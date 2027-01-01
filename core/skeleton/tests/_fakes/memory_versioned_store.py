"""An in-memory ``VersionedStore``: one active row per ``(kind, name)``, its versions and its ownership fields."""

from __future__ import annotations

import copy
import itertools
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tai42_contract.versioning import VersionedStore, VersionedStoreTransaction
from tai42_contract.versioning.errors import (
    DocumentActiveVersionMovedError,
    DocumentExistsError,
    DocumentNotFoundError,
    DocumentVersionNotFoundError,
)
from tai42_contract.versioning.models import ActiveVersion, DocumentRecord, DocumentVersion


class MemoryTransaction:
    """The in-memory unit-of-work handle, an opaque token like the real store's."""


class MemoryVersionedStore(VersionedStore):
    """A faithful in-memory ``VersionedStore``; ``docs`` maps ``(kind, name)`` to its id, its active version, its
    versions' ``(body, tags)`` and its ownership fields."""

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self._ids = itertools.count(1)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[VersionedStoreTransaction]:
        # Apply-or-discard: every write done under the yielded handle commits or rolls back together.
        snapshot = copy.deepcopy(self.docs)
        try:
            yield MemoryTransaction()
        except BaseException:
            self.docs = snapshot
            raise

    async def create(
        self, kind, name, body, tags=None, *, tx: VersionedStoreTransaction | None = None, ownership=None
    ) -> DocumentRecord:
        key = (kind, name)
        if key in self.docs:
            raise DocumentExistsError(kind, name)
        self.docs[key] = {
            "id": next(self._ids),
            "active": 1,
            "versions": {1: (dict(body), list(tags or []))},
            "ownership": ownership,
        }
        return self._record(kind, name)

    async def save_version(
        self,
        kind,
        name,
        body,
        tags=None,
        *,
        tx: VersionedStoreTransaction | None = None,
        checked: ActiveVersion[Any] | None = None,
        make_active: bool = True,
    ) -> DocumentVersion:
        doc = self._require(kind, name)
        if checked is not None and (checked.record_id, checked.version) != (doc["id"], doc["active"]):
            raise DocumentActiveVersionMovedError(kind, name, checked.version)
        new_version = max(doc["versions"]) + 1
        doc["versions"][new_version] = (dict(body), list(tags or []))
        if make_active:
            doc["active"] = new_version
        return DocumentVersion(
            version=new_version, body=body, tags=list(tags or []), created_at="t", is_current=make_active
        )

    async def list(self, kind) -> list[DocumentRecord]:
        return [self._record(k, n) for (k, n) in self.docs if k == kind]

    async def list_active_version_and_body(self, kind) -> dict[str, ActiveVersion[dict[str, Any]]]:
        return {
            n: ActiveVersion(record_id=d["id"], version=d["active"], body=dict(d["versions"][d["active"]][0]))
            for (k, n), d in self.docs.items()
            if k == kind
        }

    async def get(self, kind, name) -> DocumentRecord:
        return self._record(kind, name)

    async def get_active_body(self, kind, name, *, tx=None, for_update=False) -> dict[str, Any]:
        if for_update and tx is None:
            raise ValueError("get_active_body(for_update=True) requires a tx")
        doc = self._require(kind, name)
        return dict(doc["versions"][doc["active"]][0])

    async def list_versions(self, kind, name) -> list[DocumentVersion]:
        doc = self._require(kind, name)
        return [
            DocumentVersion(version=v, body=body, tags=tags, created_at="t", is_current=v == doc["active"])
            for v, (body, tags) in sorted(doc["versions"].items())
        ]

    async def get_version(self, kind, name, version, *, tx=None) -> DocumentVersion:
        doc = self.docs.get((kind, name))
        if doc is None or version not in doc["versions"]:
            raise DocumentVersionNotFoundError(kind, name, version)
        body, tags = doc["versions"][version]
        return DocumentVersion(
            version=version, body=body, tags=tags, created_at="t", is_current=version == doc["active"]
        )

    async def rollback(
        self,
        kind,
        name,
        version,
        *,
        tx: VersionedStoreTransaction | None = None,
        checked: ActiveVersion[Any] | None = None,
    ) -> DocumentRecord:
        doc = self.docs.get((kind, name))
        if (
            doc is not None
            and checked is not None
            and (checked.record_id, checked.version) != (doc["id"], doc["active"])
        ):
            raise DocumentActiveVersionMovedError(kind, name, checked.version)
        if doc is None or version not in doc["versions"]:
            raise DocumentVersionNotFoundError(kind, name, version)
        doc["active"] = version
        return self._record(kind, name)

    async def set_ownership(self, kind, name, ownership, *, tx: VersionedStoreTransaction | None = None) -> None:
        self._require(kind, name)["ownership"] = ownership

    async def soft_delete(self, kind, name, *, tx: VersionedStoreTransaction | None = None) -> None:
        await self.delete(kind, name)

    async def delete(self, kind, name, *, tx: VersionedStoreTransaction | None = None) -> None:
        self._require(kind, name)
        del self.docs[(kind, name)]

    async def rename(
        self,
        kind,
        name,
        new_name,
        *,
        tx: VersionedStoreTransaction | None = None,
        checked: ActiveVersion[Any] | None = None,
    ) -> DocumentRecord:
        if (kind, new_name) in self.docs:
            raise DocumentExistsError(kind, new_name)
        doc = self._require(kind, name)
        if checked is not None and (checked.record_id, checked.version) != (doc["id"], doc["active"]):
            raise DocumentActiveVersionMovedError(kind, name, checked.version)
        self.docs[(kind, new_name)] = doc
        del self.docs[(kind, name)]
        return self._record(kind, new_name)

    def _record(self, kind, name) -> DocumentRecord:
        doc = self._require(kind, name)
        return DocumentRecord(
            id=doc["id"],
            kind=kind,
            name=name,
            active_version=doc["active"],
            is_active=True,
            created_at="t",
            ownership=doc["ownership"],
        )

    def _require(self, kind, name) -> dict[str, Any]:
        doc = self.docs.get((kind, name))
        if doc is None:
            raise DocumentNotFoundError(kind, name)
        return doc
