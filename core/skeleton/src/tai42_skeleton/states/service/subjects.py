"""The states facet's subject resolution: the declaration's ``default_subject_kind`` read from the store."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.models import StateSubject
from tai42_kit.states.subjects import resolve_subject_reference

from tai42_skeleton.states.service.base import _StatesServiceBase


class _SubjectMixin(_StatesServiceBase):
    async def resolve_subject(self, state: str, ref: str | Mapping[str, Any] | None) -> StateSubject:
        """Resolve the subject reference ``ref`` for ``state`` under the ambient context.

        Only a key string and ``None`` read the declaration (for its ``default_subject_kind``);
        on an undeclared state they raise :class:`StateNotFoundError`. A mapping resolves with no
        store read: the record door it addresses admits the subject against the declaration and
        refuses an undeclared state there.
        """
        self._ensure_available()
        ctx = self.context()

        async def default_kind() -> str:
            scalars = await self._store.declaration_scalars(state)
            if scalars is None:
                raise StateNotFoundError(f"no state declared as {state!r}")
            return scalars[2]

        return await resolve_subject_reference(state, ref, default_kind=default_kind, ctx=ctx)
