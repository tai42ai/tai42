"""The concrete validate + apply service composed from its concern mixins.

Holds the store and the consumer-owned registries; every method refuses loudly while the
feature is off. The feature gate reads ``states_store_configured`` THROUGH the
``states.service`` package so a test double bound at that alias drives it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.states.errors import StatesNotConfiguredError

from tai42_skeleton.states.service.attachments import _AttachmentMixin
from tai42_skeleton.states.service.attachments_lock import _AttachmentsLockMixin
from tai42_skeleton.states.service.catalog import CatalogSnapshot
from tai42_skeleton.states.service.declarations import _DeclarationMixin
from tai42_skeleton.states.service.functions import _FunctionsMixin
from tai42_skeleton.states.service.migration import _MigrationMixin
from tai42_skeleton.states.service.pending_saves import _PendingSavesMixin
from tai42_skeleton.states.service.provenance import _ProvenanceMixin
from tai42_skeleton.states.service.reconcile import _ReconcileMixin
from tai42_skeleton.states.service.records import _RecordMixin
from tai42_skeleton.states.service.registration import _RegistrationMixin
from tai42_skeleton.states.service.registries import (
    StatesAttachReconcilerRegistry,
    StatesAttachValidatorRegistry,
    StatesConsumerListerRegistry,
)
from tai42_skeleton.states.service.rendered import RenderedTemplates
from tai42_skeleton.states.service.schema_change import _SchemaChangeMixin
from tai42_skeleton.states.service.subjects import _SubjectMixin
from tai42_skeleton.states.service.template_jq import _TemplateJqMixin
from tai42_skeleton.states.service.templates import _TemplateMixin
from tai42_skeleton.states.service.unit import _UnitMixin
from tai42_skeleton.states.store import PostgresStatesStore

if TYPE_CHECKING:
    from tai42_skeleton.states.seeds import StateTemplateSeedRegistry


class StatesService(
    _ProvenanceMixin,
    _TemplateMixin,
    _FunctionsMixin,
    _TemplateJqMixin,
    _SubjectMixin,
    _SchemaChangeMixin,
    _DeclarationMixin,
    _MigrationMixin,
    _RecordMixin,
    _AttachmentMixin,
    _AttachmentsLockMixin,
    _RegistrationMixin,
    _ReconcileMixin,
    _UnitMixin,
    _PendingSavesMixin,
):
    """The one validate + apply layer.

    Holds a store, the consumer-owned registries, the version-keyed catalog snapshot and the
    rendered-template cache; every method refuses loudly while the feature is off.
    """

    def __init__(
        self,
        store: PostgresStatesStore | None = None,
        *,
        attach_validators: StatesAttachValidatorRegistry | None = None,
        attach_reconcilers: StatesAttachReconcilerRegistry | None = None,
        consumer_listers: StatesConsumerListerRegistry | None = None,
        seeds: StateTemplateSeedRegistry | None = None,
    ) -> None:
        """Bind the store and the consumer-owned validator/reconciler/lister/seed registries."""
        from tai42_skeleton.states.seeds import StateTemplateSeedRegistry

        self._store = store or PostgresStatesStore()
        self._attach_validators = attach_validators or StatesAttachValidatorRegistry()
        self._attach_reconcilers = attach_reconcilers or StatesAttachReconcilerRegistry()
        self._consumer_listers = consumer_listers or StatesConsumerListerRegistry()
        self._seeds = seeds or StateTemplateSeedRegistry()
        self._catalog = CatalogSnapshot(self._store)
        self._rendered_cache = RenderedTemplates()
        # The platform's own template-document reconciler: it settles a state's open records
        # against a declarations edit through the template's ``reconcile`` contract. A no-op
        # for a first attach or a template that declares no ``reconcile``, so it is always on.
        self._attach_reconcilers.register(self._reconcile_template_records)

    @staticmethod
    def _ensure_available() -> None:
        from tai42_skeleton.states import service as _pkg

        if not _pkg.states_store_configured():
            raise StatesNotConfiguredError(
                "the states feature is off: bind the 'states' component's database (TAI_DB_BINDING_STATES / the "
                "default database) to enable it"
            )
