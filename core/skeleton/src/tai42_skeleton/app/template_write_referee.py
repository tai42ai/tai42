"""The platform's stored-text write referee: the stored objects that refuse a new content for a text.

Two kinds of stored object read stored texts: a state template's program bodies, and the jq library's files
(:mod:`~tai42_skeleton.app.jq_library_holds`). A body reads the text it names by id and every text it includes,
extends or imports at any depth. A write of such a text is judged as the holder's own write is judged, by the acting
principal: a state template by the compile its save runs, so no write leaves a saved template whose program bodies the
writer reaches with a body it would refuse to save, and the library by the build and proof its write runs. The state
templates compile under the library the write leaves. What meets a text out of the acting principal's reach is not
judged by the write: it is judged where it renders, as its user.

The referee first reads the holders' records: the state template documents as the write leaves them, none with the
states feature off, and the texts a backup restore in progress writes. Its judgment then reads the store. During a
backup restore the write is judged on the store as the restore leaves it: the state templates and stored texts the
restore puts stand in for the stored ones, and the jq library is the one the restore leaves.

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
    from tai42_skeleton.backup.sections import restored_texts

    templates = await _state_templates_left()
    restored = await restored_texts()

    async def judgment() -> list[ReferenceHolder]:
        return await _refusals(template_id, content, templates, restored)

    return judgment


async def _state_templates_left() -> dict[str, StateTemplateDocument]:
    """The state template documents as the write leaves them, by name: the stored, the restore's in their place."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.states.backup import restored_templates
    from tai42_skeleton.states.db import states_store_configured

    if not states_store_configured():
        return {}
    templates = {document.name: document for document in await instance.app._states_service.list_templates()}
    templates.update(await restored_templates())
    return templates


async def _refusals(
    template_id: str,
    content: str | bytes,
    templates: Mapping[str, StateTemplateDocument],
    restored: Mapping[str, str],
) -> list[ReferenceHolder]:
    """The holders that refuse ``content`` at ``template_id``: the library's verdict, then ``templates`` compiled.

    ``restored`` takes the place of the stored texts at their ids, ``content`` at ``template_id``.
    """
    from tai42_skeleton.app import instance

    try:
        text = content if isinstance(content, str) else content.decode("utf-8")
    except UnicodeDecodeError:
        text = None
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
