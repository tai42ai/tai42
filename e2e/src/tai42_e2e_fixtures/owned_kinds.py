"""Two owned kinds a plugin adds through ``tai42_app.ownership``: a team thing and a personal thing.

The **board** (``e2e-boards``) is a team thing (level 2A): passed by a transfer, listed in the
existence view, removed where its owner's account ends with what it owns deleted. The **notebook**
(``e2e-notebooks``) is a personal thing (level 2B): never passed, removed with its owner's account.
Each registers at import (the registry is reset every ``start()`` and the manifest's modules
re-import), keeps its records in a JSON file of its own under ``E2E_FIXTURE_OWNED_KINDS_PATH``,
and serves three tools: a create owned by the acting principal under the owner's standing, a list
answering the caller's reach, and a use asked of the one check.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar

from tai42_contract.app import tai42_app
from tai42_contract.ownership import (
    KindNoun,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipAct,
    OwnershipLevel,
    RecordOutOfReachError,
)
from tai42_kit.ownership import records_to_remove, whole_store_registration

#: The directory the two kinds' record files live in, one file per kind.
OWNED_KINDS_PATH_ENV = "E2E_FIXTURE_OWNED_KINDS_PATH"

#: The role-gated feature the two kinds' tools sit under.
_FEATURE = "e2e"

BOARD_KIND = OwnedKind(
    level=OwnershipLevel.TEAM, key="e2e-boards", feature=_FEATURE, noun=KindNoun(one="board", many="boards")
)
NOTEBOOK_KIND = OwnedKind(
    level=OwnershipLevel.PERSONAL,
    key="e2e-notebooks",
    feature=_FEATURE,
    noun=KindNoun(one="notebook", many="notebooks"),
)


class _Titled(OwnedRecord):
    """An owned record of the fixture: its ownership fields and a title."""

    title: str


class Board(_Titled):
    """One board."""

    ownership_kind: ClassVar[OwnedKind] = BOARD_KIND


class Notebook(_Titled):
    """One notebook."""

    ownership_kind: ClassVar[OwnedKind] = NOTEBOOK_KIND


class _FileStore[R: _Titled]:
    """The records of one kind, keyed by name, in one JSON file read and written under an exclusive lock."""

    def __init__(self, model: type[R], file_name: str) -> None:
        self._model = model
        self._file_name = file_name

    def _path(self) -> Path:
        root = os.environ.get(OWNED_KINDS_PATH_ENV)
        if not root:
            raise RuntimeError(f"{OWNED_KINDS_PATH_ENV} names no directory for the fixture's owned kinds")
        return Path(root) / self._file_name

    @contextmanager
    def _locked(self, *, write: bool) -> Iterator[dict[str, Any]]:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            handle.seek(0)
            raw = handle.read()
            records: dict[str, Any] = json.loads(raw) if raw else {}
            yield records
            if write:
                handle.seek(0)
                handle.truncate()
                handle.write(json.dumps(records))

    def read_all(self) -> list[tuple[str, R]]:
        with self._locked(write=False) as records:
            return [(name, self._model.model_validate(raw)) for name, raw in sorted(records.items())]

    def get(self, name: str) -> R | None:
        with self._locked(write=False) as records:
            raw = records.get(name)
        return None if raw is None else self._model.model_validate(raw)

    def put(self, name: str, record: R, *, create: bool) -> None:
        with self._locked(write=True) as records:
            if create == (name in records):
                raise ValueError(f"{record.ownership_kind.noun.one} {name} " + ("exists" if create else "is gone"))
            records[name] = record.model_dump(mode="json")

    def remove_owned_by(self, owner: str, names: Sequence[str]) -> list[str]:
        with self._locked(write=True) as records:
            standing = [(name, self._model.model_validate(raw)) for name, raw in records.items()]
            leaving = records_to_remove(owner, names, standing)
            for name in leaving:
                records.pop(name, None)
        return list(leaving)


_BOARDS: _FileStore[Board] = _FileStore(Board, "boards.json")
_NOTEBOOKS: _FileStore[Notebook] = _FileStore(Notebook, "notebooks.json")


def _registration[R: _Titled](kind: OwnedKind, store: _FileStore[R]) -> OwnedKindRegistration:
    async def read_all() -> list[tuple[str, R]]:
        return store.read_all()

    async def rewrite(name: str, _as_read: R, record: R) -> None:
        store.put(name, record, create=False)

    async def remove_with_owner(owner: str, names: Sequence[str]) -> list[str]:
        return store.remove_owned_by(owner, names)

    return whole_store_registration(kind, read_all=read_all, rewrite=rewrite, remove_with_owner=remove_with_owner)


tai42_app.ownership.register(_registration(BOARD_KIND, _BOARDS))
tai42_app.ownership.register(_registration(NOTEBOOK_KIND, _NOTEBOOKS))


async def _create[R: _Titled](store: _FileStore[R], model: type[R], name: str, title: str) -> dict[str, Any]:
    async with tai42_app.ownership.owned_create(model.ownership_kind) as owner:
        record = model(owner=owner, title=title)
        store.put(name, record, create=True)
    return {"name": name, **record.model_dump(mode="json")}


async def _listed[R: _Titled](store: _FileStore[R]) -> list[dict[str, Any]]:
    reached = await tai42_app.ownership.in_reach(store.read_all())
    return [{"name": name, **record.model_dump(mode="json")} for name, record in reached]


async def _used[R: _Titled](store: _FileStore[R], kind: OwnedKind, name: str) -> dict[str, Any]:
    record = store.get(name)
    if record is None:
        raise RecordOutOfReachError(kind, name)
    await tai42_app.ownership.check(record, OwnershipAct.USE, name=name)
    return {"name": name, "used": True, "title": record.title}


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_board_create(name: str, title: str) -> dict[str, Any]:
    """Create the board ``name``, owned by the acting principal and private."""
    return await _create(_BOARDS, Board, name, title)


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_board_list() -> list[dict[str, Any]]:
    """Every board in the caller's reach."""
    return await _listed(_BOARDS)


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_board_use(name: str) -> dict[str, Any]:
    """Use the board ``name``: refused when it is not in the caller's reach or is disabled."""
    return await _used(_BOARDS, BOARD_KIND, name)


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_notebook_create(name: str, title: str) -> dict[str, Any]:
    """Create the notebook ``name``, owned by the acting principal and private."""
    return await _create(_NOTEBOOKS, Notebook, name, title)


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_notebook_list() -> list[dict[str, Any]]:
    """Every notebook in the caller's reach: the caller's own."""
    return await _listed(_NOTEBOOKS)


@tai42_app.tools.tool(tags={"e2e"})
async def e2e_notebook_use(name: str) -> dict[str, Any]:
    """Use the notebook ``name``: refused when it is not the caller's own."""
    return await _used(_NOTEBOOKS, NOTEBOOK_KIND, name)
