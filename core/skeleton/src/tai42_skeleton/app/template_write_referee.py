"""The platform's stored-text write referee: the stored objects that refuse a new content for a text.

Two kinds of stored object read stored texts: a state template's program bodies, and the jq library's files
(:mod:`~tai42_skeleton.app.jq_library_holds`). A body reads the text it names by id and every text it includes,
extends or imports at any depth. A write of such a text is judged as the holder's own write is judged, by the acting
principal: a state template by the compile its save runs, so no write leaves a saved template whose program bodies the
writer reaches with a body it would refuse to save, and the library by the build and proof its write runs. The state
templates compile under the library the write leaves. What meets a text out of the acting principal's reach is not
judged by the write: it is judged where it renders, as its user.

The referee first reads the holders' stored records: the state template documents, none with the states feature off.
Its judgment then reads the store and the views of what a backup restore in progress writes. During a restore the
write is judged on the store as the restore leaves it: the state templates and stored texts the restore puts stand in
for the stored ones, and the jq library is the one the restore leaves.

Each holder: the library's first (:mod:`~tai42_skeleton.app.jq_library_holds`); then a state template's, locator
``{"template": <id>, "site": <sites>}``, summary
``state template '<name>' uses '<id>' at <sites>; the new text fails there: <reason>``, in template name order; each
carrying its kind's feature tag (:mod:`~tai42_skeleton.tools.holder_kinds`).
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext

from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.data.jq_library import pinned

from tai42_skeleton.app.jq_library_holds import library_write_verdict
from tai42_skeleton.template.store_writes import WriteJudgment
from tai42_skeleton.tools import holder_kinds


async def stored_text_write_referee(template_id: str, content: str | bytes) -> WriteJudgment:
    """Read the records a write of ``content`` at ``template_id`` is judged against; answer the write's judgment.

    The judgment answers every stored object that refuses ``content`` as the new text stored at ``template_id``.
    """
    stored = await _stored_state_templates()

    async def judgment() -> list[ReferenceHolder]:
        return await _refusals(template_id, content, stored)

    return judgment


async def _stored_state_templates() -> dict[str, StateTemplateDocument]:
    """The stored state template documents, by name; ``{}`` with the states feature off."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.states.db import states_store_configured

    if not states_store_configured():
        return {}
    return {document.name: document for document in await instance.app._states_service.list_templates()}


async def _refusals(
    template_id: str, content: str | bytes, stored: Mapping[str, StateTemplateDocument]
) -> list[ReferenceHolder]:
    """The holders that refuse ``content`` at ``template_id``: the library's verdict, then the templates compiled.

    The templates are ``stored``, the restore's in their place; the texts the restore writes take the place of the
    stored texts at their ids, ``content`` at ``template_id``.
    """
    from tai42_skeleton.app import instance
    from tai42_skeleton.backup.storage_section import restored_texts
    from tai42_skeleton.states.backup import restored_templates

    templates = {**stored, **await restored_templates()}
    try:
        text = content if isinstance(content, str) else content.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    restored = await restored_texts()
    standing_in = {**restored, template_id: text} if text is not None else dict(restored)
    verdict = await library_write_verdict(template_id, text, standing_in)
    holders = [] if verdict.refusal is None else [verdict.refusal]
    if not templates:
        return holders
    with nullcontext() if verdict.library is None else pinned(verdict.library):
        refusals = await instance.app._states_service.program_body_refusals(
            template_id, text, templates=templates, standing_in=standing_in
        )
    kind = holder_kinds.STATE_TEMPLATE
    return holders + [
        kind.holder(
            name=refusal.template,
            locator={"template": template_id, "site": ", ".join(refusal.sites)},
            summary=(
                f"{kind.kind} {refusal.template!r} uses {template_id!r} at {', '.join(refusal.sites)}; "
                f"the new text fails there: {refusal.reason}"
            ),
        )
        for refusal in refusals
    ]


__all__ = ["stored_text_write_referee"]
