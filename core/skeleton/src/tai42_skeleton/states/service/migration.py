"""The migration of a state's stored documents: what its jq program reads, its compile, its run, its history.

A change of a state's schema that carries a :class:`~tai42_contract.states.StateMigration` has its program
checked here before anything is drained or locked, and evaluated here once per stored record under the
declaration's lock. The store writes what comes back; nothing here reads or writes a record.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from tai42_contract.ownership import OwnershipAct
from tai42_contract.states import StateMigration, StateMigrationEntry
from tai42_contract.states.errors import MigrationFailedError, MigrationProgramError
from tai42_kit.states.record_validation import document_reasons
from tai42_kit.states.template_jq import record_subtree
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import compile_check, run_jq_bounded
from tai42_kit.utils.data.json_schema_util import schema_validator

from tai42_skeleton.ownership import acting_owner
from tai42_skeleton.states.service.base import _StatesServiceBase

# The jq variable a migration program reads the record's subject from, beside its binding's variables.
_SUBJECT_VARIABLE = "subject"


def nothing_to_migrate(state: str) -> MigrationProgramError:
    """The refusal of a migration given for a state that is not declared."""
    return MigrationProgramError(f"state {state!r} is not declared, so there is nothing to migrate from")


@dataclass(frozen=True, slots=True)
class ProgramBinding:
    """What a migration program reads as ``.`` and where its result goes.

    ``path`` is the place in the document the program owns: empty for the program of a state's operator, which
    reads and returns the whole document; the attach path for the program of a template's author, which reads and
    returns the attached subtree as the template's other programs read it. ``parameters`` are then the
    attachment's effective parameters, bound as ``$parameters``, ``declarations`` its declarations, bound as
    ``$declarations``, and ``prelude`` the template's sibling defs, which read both.
    """

    path: tuple[str, ...] = ()
    parameters: dict[str, Any] | None = None
    declarations: dict[str, Any] | None = None
    prelude: str = ""

    @property
    def variables(self) -> dict[str, Any]:
        """The variables bound beside ``$subject``."""
        bound = {"parameters": self.parameters, "declarations": self.declarations}
        return {name: value for name, value in bound.items() if value is not None}

    def read(self, document: dict[str, Any]) -> dict[str, Any]:
        """The program's ``.`` in ``document``; an absent or non-object place reads as ``{}``."""
        return record_subtree(document, self.path)

    def put_back(self, document: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        """``document`` with ``result`` at ``path``; :class:`TypeError` when a value above the path is not an object.

        An empty result at an absent place leaves it absent, so a record that holds nothing there gains nothing.
        """
        if not self.path:
            return result
        root = dict(document)
        node = root
        for depth, segment in enumerate(self.path[:-1], start=1):
            below = node.get(segment, {})
            if not isinstance(below, dict):
                raise TypeError(f"the record holds a value at {list(self.path[:depth])} that is not a JSON object")
            node[segment] = dict(below)
            node = node[segment]
        if not result and self.path[-1] not in node:
            return document
        node[self.path[-1]] = result
        return root


#: The binding of a program over the whole document.
WHOLE_DOCUMENT = ProgramBinding()


@asynccontextmanager
async def giver_view(migration: StateMigration | None) -> AsyncIterator[None]:
    """Inside the block, a state's ``migration`` composes in the view of the acting principal, who gives it."""
    if migration is None:
        yield
        return
    async with bound_view(acting_owner()):
        yield


async def check_migration_program(of: str, migration: StateMigration, binding: ProgramBinding = WHOLE_DOCUMENT) -> None:
    """Refuse a migration of ``of`` (a state or a template, as a message names it) whose program does not compile."""
    try:
        await compile_check(
            migration.program, prelude=binding.prelude, variables=(_SUBJECT_VARIABLE, *binding.variables)
        )
    except JqProgramError as exc:
        raise MigrationProgramError(f"the migration program of {of} does not compile: {exc}") from exc


async def check_given_migration(state: str, migration: StateMigration | None) -> None:
    """:func:`check_migration_program` of the migration given for ``state``, in its giver's view; nothing for none."""
    if migration is not None:
        async with giver_view(migration):
            await check_migration_program(f"state {state!r}", migration)


def record_migrator(
    state: str,
    migration: StateMigration,
    effective_schema: dict[str, Any],
    *,
    binding: ProgramBinding,
    extra: dict[str, Any],
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Map one record row to its document in the shape ``effective_schema`` declares.

    Raises :class:`MigrationFailedError` naming the record, with ``extra`` beside it, when the program fails on
    it, does not emit exactly one JSON object, or makes a document the schema refuses.
    """
    validator = schema_validator(effective_schema)

    async def migrate(row: dict[str, Any]) -> dict[str, Any]:
        subject = {
            "target_kind": row["target_kind"],
            "target_name": row["target_name"],
            "kind": row["subject_kind"],
            "key": row["subject_key"],
        }

        def failed(reason: str) -> MigrationFailedError:
            return MigrationFailedError(
                f"the migration of state {state!r} failed on the record "
                f"{subject['target_kind']}/{subject['target_name']} {subject['kind']}/{subject['key']}: {reason}; "
                f"nothing was changed",
                extra={**extra, "subject": subject, "reason": reason},
            )

        try:
            emitted = await run_jq_bounded(
                migration.program,
                binding.read(row["data"]),
                1,
                prelude=binding.prelude,
                variables={_SUBJECT_VARIABLE: subject, **binding.variables},
            )
        except JqProgramError as exc:
            raise failed(str(exc)) from exc
        if not emitted:
            raise failed("the program emitted no value where exactly one is required")
        if len(emitted) > 1:
            raise failed("the program emitted more than one value where exactly one is required")
        if not isinstance(emitted[0], dict):
            raise failed("the program emitted a value that is not a JSON object")
        try:
            document = binding.put_back(row["data"], emitted[0])
        except TypeError as exc:
            raise failed(str(exc)) from exc
        if reasons := document_reasons(validator, document):
            raise failed(
                "the new schema refuses the migrated document: " + "; ".join(f"{r.path}: {r.message}" for r in reasons)
            )
        return document

    return migrate


class _MigrationMixin(_StatesServiceBase):
    async def list_migrations(self, name: str) -> list[StateMigrationEntry]:
        """The migrations applied to the state, newest first; asks the state's READ."""
        self._ensure_available()
        await self._asked_scalars(name, OwnershipAct.READ)
        return [StateMigrationEntry.model_validate(row) for row in await self._store.list_migrations(name)]
