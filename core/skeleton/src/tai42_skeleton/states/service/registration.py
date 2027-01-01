"""Consumer registration and the seams that run registered validators/reconcilers.

A consumer registers a lister, an attach validator, an attach reconciler, or a template
seed; the attach doors run every registered validator (before any write) then every
reconciler (on the attach transaction, before the write), and the seed applier creates each
shipped template seed absent from the store while the feature is on.
"""

from __future__ import annotations

from functools import partial
from typing import Any, Literal

from psycopg import AsyncConnection
from tai42_contract.ownership import OwnershipAct
from tai42_contract.states.consumer_seams import (
    AttachReconcileContext,
    AttachReconciler,
    AttachValidator,
    ConsumerLister,
)
from tai42_contract.states.errors import TemplateValidationError
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.states.db import states_store_configured
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.reconcile_support import _AttachReconcileRecords
from tai42_skeleton.states.service.templates import TemplateWrite


class _RegistrationMixin(_StatesServiceBase):
    def register_consumer_lister(self, kind: str, lister: ConsumerLister) -> None:
        self._consumer_listers.register(kind, lister)

    async def holders_of(self, states: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        """Every holder of each of ``states``, whoever asks: each registered lister, asked once for them all."""
        from tai42_skeleton.ownership.holders import holders_by_name

        return await holders_by_name(list(self._consumer_listers.all().values()), sorted(states))

    async def consumers(self, state: str) -> list[ReferenceHolder]:
        """Every holder of ``state`` (:meth:`holders_of`), once its READ is asked."""
        self._ensure_available()
        await self._asked_scalars(state, OwnershipAct.READ)
        return (await self.holders_of(frozenset({state})))[state]

    def register_attach_validator(self, validator: AttachValidator) -> None:
        self._attach_validators.register(validator)

    async def _run_attach_validators(
        self,
        state: str,
        path: list[str],
        template_doc: StateTemplateDocument,
        declarations: dict[str, Any],
        effective: dict[str, Any],
    ) -> None:
        """Run every registered attach validator BEFORE any write.

        Each gets the state name, the attachment's path, the template document, the attach's
        declaration values, and the state's effective schema. A validator raises loudly (a
        :class:`TemplateValidationError`) to refuse the door.
        """
        for validator in self._attach_validators.all():
            await validator(state, list(path), template_doc, declarations, effective)

    def register_attach_reconciler(self, reconciler: AttachReconciler) -> None:
        self._attach_reconcilers.register(reconciler)

    async def _run_attach_reconcilers(
        self,
        state: str,
        template_doc: StateTemplateDocument,
        operation: Literal["attach", "update_declarations"],
        *,
        owner: str,
        path: list[str],
        parameters: dict[str, Any],
        previous_declarations: dict[str, Any] | None,
        new_declarations: dict[str, Any],
        options: dict[str, Any],
        conn: AsyncConnection[Any],
    ) -> None:
        """Run the platform's own reconciler, then each registered one, AFTER the validators and BEFORE the write.

        Each gets a :class:`AttachReconcileContext` whose record door writes on the caller's transaction
        ``conn`` — so a reconciler's writes commit with the attach or roll back together with
        a refusal. A reconciler raises (a :class:`TemplateValidationError`, named with the
        template and state) to refuse the attach, or writes its record changes through the record
        door and returns so the attach commits with them. Any other exception propagates with the
        template and state named — never swallowed. ``owner`` is the template's.
        """
        context = AttachReconcileContext(
            state=state,
            template=template_doc,
            operation=operation,
            path=path,
            parameters=parameters,
            previous_declarations=previous_declarations,
            new_declarations=new_declarations,
            options=options,
            records=_AttachReconcileRecords(self, state, conn),
        )
        # The registry holds the consumers' reconcilers alone and is emptied at every start.
        for reconciler in (partial(self._reconcile_template_records, owner=owner), *self._attach_reconcilers.all()):
            try:
                await reconciler(context)
            except TemplateValidationError:
                raise
            except Exception as exc:
                raise RuntimeError(
                    f"attach reconciler for template {template_doc.name!r} on state {state!r} failed: {error_text(exc)}"
                ) from exc

    def register_template_seed(self, doc: StateTemplateDocument) -> None:
        self._seeds.register(doc)

    async def apply_template_seeds(self) -> None:
        """Create each shipped template seed that is absent from the store (a no-op while the feature is off)."""
        if not states_store_configured():
            return
        from tai42_skeleton.states.seeds import apply_template_seeds

        await apply_template_seeds(self._store, seeds=self._seeds.seeds(), prepare=self._prepare_seed)

    async def _prepare_seed(self, doc: StateTemplateDocument) -> TemplateWrite:
        """What a seed is stored as: validated exactly as a template upload, refused naming the seed."""
        try:
            return await self._validated_template_write(doc, DEPLOYMENT_PRINCIPAL)
        except TemplateValidationError as exc:
            raise TemplateValidationError(f"state-template seed {doc.name!r} does not validate: {exc}") from exc
