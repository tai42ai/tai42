"""The states facet's subject resolution: the declaration's ``default_subject_kind`` read from the store."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_contract.ownership import OwnershipAct, PrincipalId
from tai42_contract.states.models import StateSubject
from tai42_kit.states.subjects import resolve_subject_reference

from tai42_skeleton.states.service.base import _StatesServiceBase


class _SubjectMixin(_StatesServiceBase):
    async def resolve_subject(
        self, state: str, ref: str | Mapping[str, Any] | None, *, principal: PrincipalId | None = None
    ) -> StateSubject:
        """Resolve the subject reference ``ref`` for ``state`` under the ambient context.

        Only a key string and ``None`` read the declaration (for its ``default_subject_kind``), and ask the state's
        USE of ``principal``, the acting one where ``None``. A mapping resolves with no store read: the record
        door it addresses asks the state and admits the subject against the declaration there.
        """
        self._ensure_available()
        ctx = self.context()

        async def default_kind() -> str:
            return (await self._asked_scalars(state, OwnershipAct.USE, principal=principal)).default_subject_kind

        return await resolve_subject_reference(state, ref, default_kind=default_kind, ctx=ctx)
