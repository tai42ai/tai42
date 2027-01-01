"""The jq library functions the stored attachments make: two for each input program of each attached template."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tai42_contract.jq_library import FunctionText
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
from tai42_kit.compute import compute_pool
from tai42_kit.states.template_jq import attachment_functions
from tai42_kit.states.templates import effective_parameters
from tai42_kit.utils.data.jq_errors import JqLibraryError
from tai42_kit.utils.data.jq_library import build_library
from tai42_kit.utils.data.jq_settings import jq_settings

from tai42_skeleton.states.db import states_store_configured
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
    owner: str
    """The template's owner, in whose view the calls of its programs are read."""


@dataclass(frozen=True, slots=True)
class StoredAttachedPrograms:
    """A stored attachment's programs and the ownership of the state they are attached on."""

    programs: AttachedPrograms
    state_ownership: StateOwnership


class SharedFunctionError(JqLibraryError):
    """Attachments that make one jq function; the message names the first two.

    ``states`` are those of every attachment that makes a function another makes too.
    """

    def __init__(self, message: str, states: frozenset[str]) -> None:
        """Refuse with the library's own ``message`` the functions the attachments on ``states`` share."""
        super().__init__(message, states)
        self.message = message
        self.states = states

    def __str__(self) -> str:
        """The library's own message."""
        return self.message


def input_programs(template_jq: Mapping[str, Any] | None, programs: Mapping[str, str]) -> dict[str, str]:
    """The ``programs`` a stored ``template_jq`` section names as input programs."""
    return {name: programs[name] for name, program in (template_jq or {}).items() if program["purpose"] == "input"}


def library_functions(attached: Sequence[AttachedPrograms]) -> list[FunctionText]:
    """The functions of every attachment of ``attached``, in their order.

    Each that runs a program carries the attachment's declarations and parameters as its values.
    """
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
            owner=one.owner,
        )
    ]


async def functions_in_worker(attached: Sequence[AttachedPrograms]) -> list[FunctionText]:
    """:func:`library_functions` of ``attached``, made in a compute worker: every program is read whole."""
    return await compute_pool().run(library_functions, list(attached), timeout=jq_settings().timeout_seconds)


def _build_functions(attached: Sequence[AttachedPrograms]) -> None:
    made = [(one.state, library_functions([one])) for one in attached]
    try:
        build_library({}, [function for _state, functions in made for function in functions])
    except JqLibraryError as exc:
        makers: defaultdict[str, list[str]] = defaultdict(list)
        for state, functions in made:
            for function in functions:
                makers[function.key].append(state)
        shared = frozenset(state for states in makers.values() if len(states) > 1 for state in states)
        raise SharedFunctionError(str(exc), shared) from exc


class _FunctionsMixin(_StatesServiceBase):
    async def template_ownership(self) -> list[tuple[str, StateTemplateOwnership]]:
        """Every template's name and its ownership; none while the feature is off."""
        return await self._store.list_template_ownership() if states_store_configured() else []

    async def attached_programs(self) -> list[StoredAttachedPrograms]:
        """Every stored attachment with its input programs; none while the feature is off."""
        if not states_store_configured():
            return []
        return [
            StoredAttachedPrograms(
                AttachedPrograms(
                    state=row["state"],
                    template=row["template"],
                    path=tuple(row["path"] or ()),
                    parameters=effective_parameters(
                        StateTemplateDocument.model_validate(row["body"]), row["parameters"]
                    ),
                    declarations=dict(row["declarations"] or {}),
                    programs=input_programs(row["body"].get("template_jq"), row["programs"]),
                    owner=row["template_ownership"].owner,
                ),
                row["state_ownership"],
            )
            for row in await self._store.list_attached_programs()
        ]

    async def _refuse_shared_functions(
        self, written: Sequence[AttachedPrograms], *, replaced: str | None = None
    ) -> None:
        """Refuse a write whose attachments ``written`` make a function another attachment makes.

        The stored attachments of the template ``replaced`` are left out. Raises
        :class:`SharedFunctionError` naming the function and both its attachments.
        """
        if not any(one.programs for one in written):
            return
        stored = [one.programs for one in await self.attached_programs() if one.programs.template != replaced]
        await compute_pool().run(_build_functions, [*stored, *written], timeout=jq_settings().timeout_seconds)
