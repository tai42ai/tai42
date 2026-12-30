"""The attachments read: what the store holds of each, and what of its template a binding and an attach form read."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from tai42_contract.ownership import OwnershipAct
from tai42_contract.states.attachments import AttachedProgram, AttachedTemplate, StateAttachmentRow
from tai42_contract.states.models import StateTemplateDocument

from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.catalog import StateEntry, StoredTemplate


class _AttachmentReadsMixin(_StatesServiceBase):
    async def list_attachments(self, state: str | None = None, *, template: str | None = None) -> list[dict[str, Any]]:
        """The attachments of ``state``, of ``template``, or every one, whoever asks; none for an undeclared state."""
        self._ensure_available()
        if state is not None:
            entry = await self._catalog.catalog_entry(state)
            return [] if entry is None else _entry_rows(state, entry, template)
        rows = await (
            self._store.list_all_attachments()
            if template is None
            else self._store.list_attachments_of_template(template)
        )
        stored = {name: await self._stored_template(name) for name in dict.fromkeys(row["template"] for row in rows)}
        return [_dump(row, stored[row["template"]]) for row in rows]

    async def served_attachments(self, state: str, *, template: str | None = None) -> list[dict[str, Any]]:
        """The attachments of ``state``, or its one of ``template``, once the state's READ is asked."""
        self._ensure_available()
        return _entry_rows(state, await self._asked_entry(state, OwnershipAct.READ), template)


def _entry_rows(state: str, entry: StateEntry, template: str | None) -> list[dict[str, Any]]:
    return [
        _dump(
            {
                "state": state,
                "template": a.template,
                "path": a.path,
                "parameters": copy.deepcopy(a.parameters),
                "declarations": copy.deepcopy(a.declarations),
            },
            a.attached,
        )
        for a in entry.attachments
        if template is None or a.template == template
    ]


def _dump(row: Mapping[str, Any], stored: StoredTemplate | None) -> dict[str, Any]:
    return StateAttachmentRow(
        state=row["state"],
        template=row["template"],
        path=list(row["path"]),
        parameters=dict(row["parameters"] or {}),
        declarations=dict(row["declarations"] or {}),
        attached=None if stored is None else _attached(stored),
    ).model_dump(mode="json")


def _attached(stored: StoredTemplate) -> AttachedTemplate:
    document = StateTemplateDocument.model_validate(stored.body)
    closes = None if document.reconcile is None else document.reconcile.input
    return AttachedTemplate(
        owner=stored.ownership.owner,
        enabled=stored.ownership.enabled,
        description=document.description,
        reads=document.reads,
        programs=[
            AttachedProgram(
                name=name,
                purpose=program.purpose,
                description=program.description,
                params=list(program.params),
                writes=[list(path) for path in program.writes],
            )
            for name, program in (document.template_jq or {}).items()
        ],
        declarations_schema=None if document.declarations is None else document.declarations.schema_,
        close_input_schema=None if closes is None else closes.schema_,
    )
