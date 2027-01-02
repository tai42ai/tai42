"""The platform state-template SEED applier — the template-side twin of the preset applier.

Shipped default templates are declared through the facet (``tai42_app.states.
register_template_seed``). At startup :func:`apply_template_seeds` writes each shipped
default that is absent from the store, stamping its canonical body hash as ``shipped_hash``
— the ``shipped_default`` discriminator the template catalog read exposes.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

from tai42_contract.ownership import EVERYONE
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.states.ownership import StateTemplateOwnership
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.states.store.store import PostgresStatesStore

if TYPE_CHECKING:
    from tai42_skeleton.states.service.templates import TemplateWrite

logger = logging.getLogger(__name__)

# A shipped template is the deployment's, shared with everyone.
_SHIPPED = StateTemplateOwnership(owner=DEPLOYMENT_PRINCIPAL, visibility="shared", shared_with=EVERYONE)


class StateTemplateSeedRegistry:
    """The process-wide shipped-template-seed registry behind ``app.states.register_template_seed``.

    Declaring two seeds under one name raises loudly. Reset each ``start()`` so a reload
    re-registers cleanly.
    """

    def __init__(self) -> None:
        """Start with an empty seed map."""
        self._seeds: dict[str, StateTemplateDocument] = {}

    def register(self, doc: StateTemplateDocument) -> None:
        """Register one shipped template seed, raising if its name is already registered."""
        if doc.name in self._seeds:
            raise ValueError(f"state-template seed {doc.name!r} is already registered")
        self._seeds[doc.name] = doc

    def seeds(self) -> list[StateTemplateDocument]:
        """Every registered template seed."""
        return list(self._seeds.values())

    def reset(self) -> None:
        """Clear every registered seed."""
        self._seeds.clear()


def _canonical_hash(body: dict) -> str:
    """A byte-stable content hash of a template body, stamped as its ``shipped_hash``."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def apply_template_seeds(
    store: PostgresStatesStore,
    *,
    seeds: Iterable[StateTemplateDocument],
    prepare: Callable[[StateTemplateDocument], Awaitable[TemplateWrite]],
) -> None:
    """Write each shipped default template that is absent from the store, stamping its canonical body hash.

    ``prepare`` validates a seed exactly as a template upload is validated and returns what to
    store, its programs composing in the deployment's view of the jq library (a seed that does not
    validate raises, naming it). The canonical body hash is stamped as ``shipped_hash``.
    Idempotent — a present name is left untouched.
    """
    for doc in seeds:
        if await store.get_template(doc.name) is not None:
            continue
        async with bound_view(_SHIPPED.owner):
            write = await prepare(doc)
        async with store.attached_template_write([doc.name]) as conn:
            await store.upsert_template(
                doc.name,
                write.body,
                _canonical_hash(write.body),
                programs=write.programs,
                jq_source=None,
                ownership=_SHIPPED,
                conn=conn,
            )
        logger.info("state-template seed %r: created", doc.name)


__all__ = ["StateTemplateSeedRegistry", "apply_template_seeds"]
