"""The platform's stored-text write referee: the stored objects that refuse a new content for a text.

A state template compiles its program bodies when it is saved, and a body reads stored texts: the
text it names by id, and every text it includes, extends or imports at any depth. A write of such a
text is judged by the same compile, by the acting principal, so no write leaves a saved template
whose program bodies the writer reaches with a body it would refuse to save. A body that reads a
text out of the acting principal's reach is not judged by the write: it is judged where it renders,
as its user. During a backup restore the write is judged on the store as the restore leaves it: the
state templates and stored texts the restore puts stand in for the stored ones, and every program
compiles under the jq library the restore leaves. With the states feature off it answers
``[]`` without reading a store; a template it cannot read raises.

Each holder: locator ``{"template": <id>, "site": <sites>}``, summary
``state template '<name>' uses '<id>' at <sites>; the new text fails there: <reason>``, in
template name order, carrying the kind's feature tag (:mod:`~tai42_skeleton.tools.holder_kinds`).
"""

from __future__ import annotations

from contextlib import nullcontext

from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.data.jq_library import pinned

from tai42_skeleton.tools import holder_kinds


async def stored_text_write_refusals(template_id: str, content: str | bytes) -> list[ReferenceHolder]:
    """Every stored object that refuses ``content`` as the new text stored at ``template_id``."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.backup.jq_library_section import restored_library
    from tai42_skeleton.backup.sections import restored_texts
    from tai42_skeleton.states.backup import restored_templates
    from tai42_skeleton.states.db import states_store_configured

    if not states_store_configured():
        return []
    restored = await restored_library()
    with nullcontext() if restored is None else pinned(restored):
        refusals = await instance.app._states_service.program_body_refusals(
            template_id, content, templates=await restored_templates(), texts=await restored_texts()
        )
    kind = holder_kinds.STATE_TEMPLATE
    return [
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


__all__ = ["stored_text_write_refusals"]
