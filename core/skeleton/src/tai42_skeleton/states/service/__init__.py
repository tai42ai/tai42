"""The one validate + apply layer over the subject-keyed record store — the platform half of the state feature.

Holds a :class:`~tai42_skeleton.states.store.PostgresStatesStore`; every door refuses
loudly (:class:`~tai42_contract.states.errors.StatesNotConfiguredError`, 501) while the
``states`` component's database is unbound. The service owns subject validation (the
``person`` kind against the identity store), the effective-schema composer, the template
lifecycle, and the WRITE-PROVENANCE CHOKEPOINT: it completes a consumer's
:class:`~tai42_contract.states.WriteOrigin` into a
:class:`~tai42_contract.states.CompletedOrigin` — stamping ``door``/``actor``/``turn_id``
from the ambient :class:`~tai42_contract.states.StateContext` its door deposited, a write
under no context refused — so the audit ledger is never optional or forgeable.
"""

from __future__ import annotations

from tai42_skeleton.states.context import current_state_context, state_context
from tai42_skeleton.states.service.registries import (
    StatesAttachReconcilerRegistry,
    StatesAttachValidatorRegistry,
    StatesConsumerListerRegistry,
)
from tai42_skeleton.states.service.service import StatesService

__all__ = [
    "StatesAttachReconcilerRegistry",
    "StatesAttachValidatorRegistry",
    "StatesConsumerListerRegistry",
    "StatesService",
    "current_state_context",
    "state_context",
]
