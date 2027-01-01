"""What the sets of an agent template's conversions share: a template that turns PDFs into text, a turn over files,
how the fake kind shows a file, and the conversions Runs lists."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tai42_e2e.content_samples import NOTES_PDF
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.runs_index import listed
from tai42_e2e.session_log import turn_reply
from tai42_e2e.session_setup import template
from tai42_e2e.waiting import wait_for_async

from ..media_formats._media_formats_support import PDF, TEXT  # noqa: TID252 the media formats' own names

PDF_TO_TEXT = {"from_format": PDF, "to_format": TEXT}

#: The platform's reader, the default for everyone of a PDF to text.
READER = "document_link_to_text"


async def converting_template(api: ApiClient, uniq: Callable[[str], str], **fields: Any) -> str:
    """A template of the fake kind whose line turns a PDF into text; its name."""
    return await template(api, uniq, conversions=[PDF_TO_TEXT], **fields)


async def uploaded_notes(api: ApiClient) -> str:
    """The caller's upload ``notes.pdf``, a PDF with a text in it; its media id."""
    return await uploaded_media(api, "notes.pdf", PDF, NOTES_PDF)


async def reply_over_files(api: ApiClient, session_id: str, text: str, *media_ids: str, turn: int = 1) -> str:
    """What the session answers to ``text`` with the files ``media_ids``, the input of its ``turn``-th turn."""
    await api.post(f"/api/sessions/{session_id}/input", json={"text": text, "attachments": list(media_ids)})
    return await turn_reply(api, session_id, count=turn)


def notes_alone(turn: int) -> str:
    """``notes.pdf`` as the fake kind shows it in turn ``turn`` with no conversion beside it."""
    return f"[.inbox/{turn}/notes.pdf application/pdf]"


def notes_with_text(turn: int) -> str:
    """``notes.pdf`` as the fake kind shows it in turn ``turn`` with its text beside it."""
    return f"[.inbox/{turn}/notes.pdf application/pdf converted: .inbox/{turn}/notes.txt text/plain]"


async def listed_conversions(api: ApiClient) -> list[dict[str, Any]]:
    """Every conversion Runs lists to the caller, one still running among them."""
    return [row for row in await listed(api) if row["door"] == "media-conversion"]


async def ended_conversions(api: ApiClient, count: int = 1) -> list[dict[str, Any]]:
    """Every conversion Runs lists to the caller, once ``count`` of them have ended."""

    async def ended() -> list[dict[str, Any]] | None:
        rows = await listed_conversions(api)
        return rows if len([row for row in rows if row.get("endedAt")]) >= count else None

    return await wait_for_async(ended, deadline=30.0, message=f"Runs never listed {count} ended conversion(s)")


__all__ = [
    "PDF_TO_TEXT",
    "READER",
    "converting_template",
    "ended_conversions",
    "listed_conversions",
    "notes_alone",
    "notes_with_text",
    "reply_over_files",
    "uploaded_notes",
]
