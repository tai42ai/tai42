"""The files a preset's caller hands it, converted by the preset's lines before its base's arguments are made."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from contextlib import suppress
from typing import Any

from tai42_contract.access_control import acting_principal
from tai42_contract.presets import PRESET_KIND

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.interactions.media_claims import MediaRefusedError, own_pending_upload, read_settled_media
from tai42_skeleton.interactions.media_ingest import bind_run_upload, run_upload_origin
from tai42_skeleton.media_formats.convert import ConvertingPlace, convert_files, converted_media
from tai42_skeleton.tools.binding.preset_tool import PresetTool
from tai42_skeleton.tools.binding.schema import marked_references


async def convert_preset_files(tool: PresetTool, arguments: Mapping[str, Any], owner: str) -> dict[str, Any]:
    """Convert the files ``arguments`` give the preset ``tool``, whose owner is ``owner``; what its map reads of them.

    The files are the references at the places the preset's input schema marks. Runs under the identity of the
    preset's caller, whose own pending uploads among them are bound to the run first. The answer has the outcome of
    each file (:class:`~tai42_contract.interactions.ConvertedMedia`) under each reference as the caller wrote it, and
    no key for a file whose format no line names. It is empty for a preset with no input map, and no result is read.
    """
    references = marked_references(tool.parameters, arguments)
    media_ids = dict.fromkeys(references.values())
    await _bind_own_uploads(media_ids)
    gone = await convert_files(ConvertingPlace(PRESET_KIND, tool.name), tool.conversions, owner, media_ids)
    if not tool.maps_input:
        return {}
    outcomes = {media_id: await converted_media(media_id, tool.conversions, gone) for media_id in media_ids}
    return {
        reference: outcome.model_dump()
        for reference, media_id in references.items()
        if (outcome := outcomes[media_id]) is not None
    }


async def _bind_own_uploads(media_ids: Collection[str]) -> None:
    """Bind each of ``media_ids`` that is a pending upload of the caller's own to the run's row."""
    principal = acting_principal()
    # Without a conversations store nothing is uploaded.
    if principal is None or not get_conversations_manager().durable:
        return
    for media_id in media_ids:
        meta = await read_settled_media(media_id)
        if meta is None or not await own_pending_upload(meta, principal=principal):
            continue
        # One that expired since it was read is a file that is gone, which its conversion answers.
        with suppress(MediaRefusedError):
            await bind_run_upload(media_id, origin=run_upload_origin(principal))


__all__ = ["convert_preset_files"]
