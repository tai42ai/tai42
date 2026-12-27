"""The jq library functions the stored attachments make: two for each input program of each attached template."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tai42_contract.jq_library import FunctionText
from tai42_kit.compute import compute_pool
from tai42_kit.states.template_jq import attachment_functions
from tai42_kit.utils.data.jq_library import build_library
from tai42_kit.utils.data.jq_settings import jq_settings

from tai42_skeleton.states.service.base import _StatesServiceBase


@dataclass(frozen=True, slots=True)
class AttachedPrograms:
    """One attachment and the rendered texts of its template's input programs, by name."""

    state: str
    template: str
    path: tuple[str, ...]
    parameters: dict[str, Any]
    declarations: dict[str, Any]
    programs: dict[str, str]


def input_programs(template_jq: Mapping[str, Any] | None, programs: Mapping[str, str]) -> dict[str, str]:
    """The ``programs`` a stored ``template_jq`` section names as input programs."""
    return {name: programs[name] for name, program in (template_jq or {}).items() if program["purpose"] == "input"}


def library_functions(attached: Sequence[AttachedPrograms]) -> list[FunctionText]:
    """The functions of every attachment of ``attached``, in their order."""
    return [
        function
        for one in attached
        for function in attachment_functions(
            state=one.state,
            template=one.template,
            path=one.path,
            declarations=one.declarations,
            parameters=one.parameters,
            programs=one.programs,
        )
    ]


async def functions_in_worker(attached: Sequence[AttachedPrograms]) -> list[FunctionText]:
    """:func:`library_functions` of ``attached``, made in a compute worker: every program is read whole."""
    return await compute_pool().run(library_functions, list(attached), timeout=jq_settings().timeout_seconds)


def _build_functions(attached: Sequence[AttachedPrograms]) -> None:
    build_library({}, library_functions(attached))


class _FunctionsMixin(_StatesServiceBase):
    async def attached_programs(self) -> list[AttachedPrograms]:
        """Every stored attachment with its input programs; none while the feature is off."""
        from tai42_skeleton.states import service as _pkg

        if not _pkg.states_store_configured():
            return []
        return [
            AttachedPrograms(
                state=row["state"],
                template=row["template"],
                path=tuple(row["path"] or ()),
                parameters=dict(row["parameters"] or {}),
                declarations=dict(row["declarations"] or {}),
                programs=input_programs(row["template_jq"], row["programs"]),
            )
            for row in await self._store.list_attached_programs()
        ]

    async def _refuse_shared_functions(
        self, written: Sequence[AttachedPrograms], *, replaced: Collection[str] = ()
    ) -> None:
        """Refuse a write whose attachments ``written`` make a function another attachment makes.

        The stored attachments of the templates ``replaced`` are left out. Raises
        :class:`~tai42_kit.utils.data.jq_errors.JqLibraryError` naming the function and both its owners.
        """
        if not any(one.programs for one in written):
            return
        stored = [one for one in await self.attached_programs() if one.template not in replaced]
        await compute_pool().run(_build_functions, [*stored, *written], timeout=jq_settings().timeout_seconds)
