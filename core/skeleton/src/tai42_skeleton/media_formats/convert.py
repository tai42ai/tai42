"""The one function that converts a place's files by its lines, and what a place hands on of each outcome.

A file's outcome stands on its stored record, one per to-format: the result, a media of its own that the file
owns, or the failure's text. A result that stands is found and nothing runs. A conversion is a run of its own under
:data:`MEDIA_CONVERSION_DOOR`, and an entry of the run it is made in where one is open. One that fails is its file's
outcome and one warning in the log; the place goes on.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from tai42_contract.access_control import acting_principal
from tai42_contract.doors import DoorDeclaration
from tai42_contract.errors import FailedCallResultError
from tai42_contract.interactions import ConvertedMedia, MediaItem, MediaKind, SuspendedInteraction
from tai42_contract.media_formats import ConversionLine, MediaConversionRecord
from tai42_contract.ownership import OwnedKind
from tai42_contract.states import StateContext
from tai42_contract.tools import RetryLevel, current_call_chain
from tai42_kit.interactions import media_ingest_settings
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import (
    CONVERSION_MEDIA_KIND,
    ConversionOutcome,
    InboundMediaMeta,
    OutcomeWrite,
)
from tai42_skeleton.interactions.media_claims import claim_media, drop_media_claim, media_refusal, settle_media_claim
from tai42_skeleton.interactions.media_ingest import store_made_media
from tai42_skeleton.interactions.parked_runs import withdraw_left_question
from tai42_skeleton.interactions.served_media import held_media_ids, load_served_media
from tai42_skeleton.interactions.served_reference import deployment_media_id, deployment_media_url
from tai42_skeleton.media_formats.answer import conversion_result
from tai42_skeleton.media_formats.formats import TEXT_FORMAT, format_label, pair_label
from tai42_skeleton.media_formats.store import read_defaults
from tai42_skeleton.ownership.standing import acting_owner
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.adapters.mcp_tool_to_func import SENT_ANSWER, SentAnswer
from tai42_skeleton.tools.binding.door_call import InProcessCall
from tai42_skeleton.tools.dispatch_gate import enforce_dispatch_gate
from tai42_skeleton.tools.door_run import outermost_run
from tai42_skeleton.tools.failed_result import result_failure

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.tools.base import Tool

    from tai42_skeleton.tools.dispatch_scope import DispatchScope

logger = logging.getLogger(__name__)

MEDIA_CONVERSION_DOOR: Final = DoorDeclaration(
    name="media-conversion",
    identity="record",
    thread="none",
    may_start=("tool-run", "model-call"),
    studio_page=None,
    owner=__name__,
)


@dataclass(frozen=True, slots=True)
class ConvertingPlace:
    """The record whose lines convert: its kind and its name."""

    kind: OwnedKind
    name: str

    def __str__(self) -> str:
        """The place as a person reads it, ``preset summarise``."""
        return f"{self.kind.noun.one} {self.name}"


class ConversionFailedError(Exception):
    """A conversion that could not be started, or whose tool gave no result a file can hold; the text says why."""


async def convert_files(
    place: ConvertingPlace, lines: Sequence[ConversionLine], owner: str, media_ids: Collection[str]
) -> frozenset[str]:
    """Convert each file of ``media_ids`` by the line of ``lines`` for its format; the ids whose file is gone.

    Called once per run of the place, under the identity the place runs as. ``owner`` is the owner of the place's
    record, whose own list of conversions counts before the one for everyone. The files are converted one after the
    other, and each one's outcome is written on its record: a result that stands there runs nothing, a failure runs
    again. A file no line names the format of, and a media with no such record, are left as they are. No failure of
    a conversion is raised; a cancel ends the running tool and is, with nothing written for its file.
    """
    if not lines or not media_ids:
        return frozenset()
    wanted = dict.fromkeys(media_ids)
    held = await held_media_ids(wanted)
    gone: set[str] = set()
    defaults = None
    for media_id in wanted:
        if media_id not in held:
            gone.add(media_id)
            _warn_gone(place, media_id)
            continue
        meta = await _file_record(media_id)
        line = _line_of(meta, lines)
        if meta is None or line is None:
            continue
        standing = meta.converted.get(line.to_format)
        if standing is not None and standing.media_id is not None:
            continue
        if defaults is None:
            defaults = await read_defaults([owner])
        default = defaults.counting_for(owner, line.from_format, line.to_format)
        if await _convert(place, line, default, owner, media_id) is OutcomeWrite.FILE_GONE:
            gone.add(media_id)
            _warn_gone(place, media_id)
    return frozenset(gone)


async def converted_media(
    media_id: str, lines: Sequence[ConversionLine], gone: Collection[str]
) -> ConvertedMedia | None:
    """The outcome of the file ``media_id`` that the line of ``lines`` for its format names; ``None`` for none.

    ``gone`` is what :func:`convert_files` answered for the same lines; a file among it has the failure of a file
    that is gone.
    """
    if media_id in gone:
        return ConvertedMedia(error=error_text(media_refusal(media_id)))
    if not lines:
        return None
    meta = await _file_record(media_id)
    line = _line_of(meta, lines)
    if meta is None or line is None:
        return None
    outcome = meta.converted.get(line.to_format)
    if outcome is None:
        return None
    if outcome.media_id is None:
        return ConvertedMedia(format=line.to_format, tool=outcome.tool, error=outcome.error)
    text = None
    if line.to_format == TEXT_FORMAT:
        text = (await load_served_media(outcome.media_id, max_bytes=None)).data.decode()
    return ConvertedMedia(
        format=line.to_format, tool=outcome.tool, url=deployment_media_url(outcome.media_id), text=text
    )


async def with_converted(
    items: Iterable[MediaItem], lines: Sequence[ConversionLine], gone: Collection[str]
) -> list[MediaItem]:
    """``items`` as a place hands them on, each file's outcome (:func:`converted_media`) on a copy of its item.

    An item with no outcome, one whose address is no media of this deployment among them, is given as it is.
    """
    handed_on: list[MediaItem] = []
    for item in items:
        media_id = deployment_media_id(item.url)
        converted = None if media_id is None else await converted_media(media_id, lines, gone)
        handed_on.append(item if converted is None else item.model_copy(update={"converted": converted}))
    return handed_on


async def _file_record(media_id: str) -> InboundMediaMeta | None:
    """The stored record of the file; ``None`` for a media that has none, as a picture a tool made."""
    manager = get_conversations_manager()
    return await manager.media_meta.get(media_id) if manager.durable else None


def _line_of(meta: InboundMediaMeta | None, lines: Sequence[ConversionLine]) -> ConversionLine | None:
    """The line whose from-format is the file's format; a place has at most one."""
    if meta is None:
        return None
    return next((line for line in lines if line.from_format == meta.mime), None)


def _warn_gone(place: ConvertingPlace, media_id: str) -> None:
    logger.warning("media conversion: the %s has a file that is gone: %s", place, error_text(media_refusal(media_id)))


async def _convert(
    place: ConvertingPlace, line: ConversionLine, default: MediaConversionRecord | None, owner: str, media_id: str
) -> OutcomeWrite:
    """Convert the file by ``line`` with ``default`` and write its outcome; what the write found.

    A result is claimed for the file before the write and is the file's once it is written; one that was not
    written has its claim dropped, and the retention reaper deletes it.
    """
    result_id: str | None = None
    error: str | None = None
    try:
        result_id = await _result_of(line, default, owner, media_id)
    except Exception as exc:
        error = error_text(exc)
    outcome = ConversionOutcome(
        tool=None if default is None else default.tool, at=datetime.now(UTC), media_id=result_id, error=error
    )
    written = await get_conversations_manager().media_meta.write_outcome(
        media_id, to_format=line.to_format, outcome=outcome
    )
    if result_id is None:
        if written is OutcomeWrite.WRITTEN:
            logger.warning(
                "media conversion: the %s has a file that was not converted: media %s, %s to %s: %s",
                place,
                media_id,
                format_label(line.from_format),
                format_label(line.to_format),
                error,
            )
    elif written is OutcomeWrite.WRITTEN:
        await settle_media_claim(result_id, kind=CONVERSION_MEDIA_KIND, record_id=media_id)
    else:
        await drop_media_claim(result_id, kind=CONVERSION_MEDIA_KIND, record_id=media_id)
    return written


async def _result_of(line: ConversionLine, default: MediaConversionRecord | None, owner: str, media_id: str) -> str:
    """The media id of the result ``default``'s tool gives for the file, stored and claimed for it."""
    # Imported here: the app's doors import this module.
    from tai42_skeleton.app import instance

    if default is None:
        raise ConversionFailedError(f"no conversion is declared for {pair_label(line.from_format, line.to_format)}")
    tool_name = default.tool
    if tool_name in current_call_chain():
        raise ConversionFailedError(f"{tool_name} cannot convert the file it was called with")
    if not await instance.app.tools.has_tool(tool_name):
        raise ConversionFailedError(f"the tool {tool_name} is not loaded")
    content = await _run(tool_name, {default.file_argument: deployment_media_url(media_id)}, line.to_format)
    # A run no principal acts in stores its result as the place's owner.
    principal = acting_owner() or owner
    result = await store_made_media(content, mime=line.to_format, principal=principal)
    await claim_media(result.media_id, kind=CONVERSION_MEDIA_KIND, record_id=media_id, principal=principal)
    return result.media_id


async def _run(tool_name: str, arguments: dict[str, Any], to_format: str) -> bytes:
    """The content of the type ``to_format`` that one run of the tool, tried once, gives.

    Outside any run it is a run of its own, about no subject and in no thread. A run that gives none is a failed one,
    and what it failed for is raised. An identity that is refused the tool is refused before a run is begun, so none is
    recorded.
    """
    # Imported here: the app's doors import this module.
    from tai42_skeleton.app import instance
    from tai42_skeleton.authz.execution import authorize_bound_dispatch

    app = instance.app
    call = _ConversionCall(tool_name, app.fastmcp, to_format)
    own_run = StateContext(door=MEDIA_CONVERSION_DOOR.name, candidates=None, thread=None, actor=acting_principal())
    with state_context(own_run) if outermost_run() else nullcontext():
        await enforce_dispatch_gate(app, tool_name)
        await authorize_bound_dispatch(tool_name, arguments)
        await app._tool_binding.run_tool(
            tool_name,
            arguments,
            offload_sync=True,
            extras={SENT_ANSWER: call.sent},
            door_call=call,
            retry=RetryLevel.NEVER,
        )
    return call.content


class _ConversionCall(InProcessCall):
    """The in-process call of a converting tool, which raises every end that gives no result for the to-format.

    It raises inside the dispatch, so the run, or the entry of the run it is part of, is recorded as failed. The
    questions of a tool that stops to ask are withdrawn first.
    """

    #: The result, once the run is recorded.
    content: bytes

    def __init__(self, name: str, fastmcp: FastMCP, to_format: str) -> None:
        """Bind the call and the format its result is of; ``sent`` holds a mounted tool's answer as it was sent."""
        super().__init__(name, fastmcp)
        self._to_format = to_format
        self.sent = SentAnswer()

    async def settle(self, scope: DispatchScope, tool: Tool, returned: Any, value: Any) -> None:
        """Record the run and keep its result; raise a pause, a failed call's result and an answer without a result."""
        if isinstance(returned, SuspendedInteraction):
            for interaction_id in dict.fromkeys([*returned.interaction_ids, *returned.caller_interaction_ids]):
                await withdraw_left_question(interaction_id)
            raise ConversionFailedError(f"{self._name} stopped to ask a question")
        failure = result_failure(returned)
        if failure is None:
            self.content = self._result_in(value)
        await super().settle(scope, tool, returned, value)
        if failure is not None:
            raise FailedCallResultError(self._name, failure.text, failure.kind)

    def _result_in(self, value: Any) -> bytes:
        """The result the run's ``value`` holds; raises where it holds none, or one over the cap of a document."""
        content = conversion_result(self._name, value, self.sent, self._to_format)
        cap = media_ingest_settings().cap_for(MediaKind.DOCUMENT)
        if len(content) > cap:
            raise ConversionFailedError(
                f"the tool {self._name} gave a result of {len(content)} bytes, over the {cap}-byte cap"
            )
        return content


__all__ = [
    "MEDIA_CONVERSION_DOOR",
    "ConvertingPlace",
    "convert_files",
    "converted_media",
    "with_converted",
]
