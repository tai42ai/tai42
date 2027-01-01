"""The rig of the conversion tests: the platform's own app over neutral tools, its files kept in process.

A file's outcome is read off its stored record, a run off the row the runs index is given.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind
from tai42_contract.media_formats import ConversionLine, MediaConversionRecord
from tai42_contract.presets import PRESET_KIND
from tai42_contract.states import StateContext
from tai42_contract.storage import Storage

from tai42_skeleton.app.media_claiming_kinds import file_names_result
from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import (
    CONVERSION_MEDIA_KIND,
    ConversionOutcome,
    InboundMediaMetaStore,
    inbound_media_blob_path,
)
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.interactions.media_claims import ClaimingKind, register_claiming_kind
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.media_formats import convert
from tai42_skeleton.media_formats.convert import ConvertingPlace, convert_files
from tai42_skeleton.media_formats.store import DefaultConversions
from tai42_skeleton.states.context import state_context

from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from ..conversations.conftest import media_meta_on_fakeredis
from ..operations.model_call._rig import on_the_platform

PDF, TEXT, PNG = "application/pdf", "text/plain", "image/png"
TO_TEXT = ConversionLine(from_format=PDF, to_format=TEXT)
TO_PNG = ConversionLine(from_format=PDF, to_format=PNG)
PLACE = ConvertingPlace(PRESET_KIND, "summarise")
MISSING = "m" * 43

#: The input of a tool that takes a file, by the argument the rig's conversions name.
TAKES_SOURCE = {"type": "object", "properties": {"source": {"type": "string"}}, "required": ["source"]}


async def store_file(
    files: InboundMediaMetaStore,
    storage: Storage,
    media_id: str,
    *,
    mime: str = PDF,
    filename: str = "file",
    pending_of: str | None = None,
) -> None:
    """Store a file and its record: a message's or, with ``pending_of``, an upload that principal has sent nowhere."""
    path = inbound_media_blob_path(media_id)
    content = b"%PDF-1.7 the file"
    await storage.upload_bytes(path, content, content_type=mime)
    await files.put(
        media_id,
        mime=mime,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        filename=filename,
        kind=MediaKind.DOCUMENT,
        storage_path=path,
        pending=pending_of is not None,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id="msg-1" if pending_of is None else None,
        expiry_at=time.time() + 3600,
        owner_principal=pending_of or "bob",
    )


@dataclass
class Rig:
    """The platform's app, the runs index, the files' records, the lists of conversions and their reads."""

    app: Any
    runs: RecordingRunIndexStore
    files: InboundMediaMetaStore
    declared: dict[tuple[str | None, str, str], MediaConversionRecord] = field(default_factory=dict)
    reads: list[list[str]] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)

    async def upload(self, name: str = "a", *, mime: str = PDF, pending_of: str | None = None) -> str:
        """Store a file (:func:`store_file`) under the media id made of ``name``; that id."""
        media_id = name * 43
        await store_file(self.files, self.app.storage.provider, media_id, mime=mime, pending_of=pending_of)
        return media_id

    def declare(self, tool: str, *, owner: str | None = None, to_format: str = TEXT) -> None:
        """Make ``tool`` the default of PDF to ``to_format`` in the list of ``owner``, everyone's for ``None``."""
        self.declared[owner, PDF, to_format] = MediaConversionRecord(
            owner=owner,
            from_format=PDF,
            to_format=to_format,
            tool=tool,
            file_argument="source",
            is_default=True,
            declared_by="bob",
            declared_at=datetime.now(UTC),
        )

    def serve(self, answer: Callable[[], Any], *, name: str = "reader", to_format: str = TEXT) -> None:
        """Serve a tool that notes the source it is given and answers ``answer()``; it is the pair's default."""

        async def reads_source(source: str):
            """Read the source."""
            self.sources.append(source)
            return answer()

        self.app.tools.tool(force=True, name=name)(reads_source)
        self.declare(name, to_format=to_format)

    async def convert(self, *media_ids: str, line: ConversionLine = TO_TEXT) -> frozenset[str]:
        """Convert the files for a place of ``alice`` with the one line."""
        return await convert_files(PLACE, [line], "alice", media_ids)

    async def outcome(self, media_id: str, line: ConversionLine = TO_TEXT) -> ConversionOutcome | None:
        """What the file's record holds for the line's to-format."""
        meta = await self.files.get(media_id)
        assert meta is not None
        return meta.converted.get(line.to_format)

    async def content(self, media_id: str, line: ConversionLine = TO_TEXT) -> bytes:
        """The bytes of the file's result, as they are served."""
        outcome = await self.outcome(media_id, line)
        assert outcome is not None, "the file has no outcome"
        assert outcome.media_id is not None, outcome.error
        served = await load_served_media(outcome.media_id, max_bytes=None)
        assert served.mime == line.to_format
        return served.data

    async def error(self, media_id: str, line: ConversionLine = TO_TEXT) -> str | None:
        """The failure the file's record holds for the line's to-format; it has no result."""
        outcome = await self.outcome(media_id, line)
        assert outcome is not None, "the file has no outcome"
        assert outcome.media_id is None
        return outcome.error


@asynccontextmanager
async def converting(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    """The platform converting as ``alice``, its files kept in process and its lists of conversions the rig's."""
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    extensions = {"extensions_modules": ["tests.presets._ext_fixtures"]}
    async with media_meta_on_fakeredis(monkeypatch), on_the_platform(monkeypatch, extensions) as app:
        # Set once the app stands: its start reads the conversations of a deployment that has a Redis for them.
        monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
        conversations_settings.cache_clear()
        conversations_cache._CONVERSATIONS_MANAGER_CACHE.clear()
        monkeypatch.setattr(media_claims, "_KINDS", dict(media_claims._KINDS))
        register_claiming_kind(
            ClaimingKind(name=CONVERSION_MEDIA_KIND, names_media=file_names_result, retention_seconds=None)
        )
        rig = Rig(app, runs, get_conversations_manager().media_meta)

        async def read_defaults(owners: Sequence[str]) -> DefaultConversions:
            rig.reads.append(list(owners))
            return DefaultConversions(dict(rig.declared))

        monkeypatch.setattr(convert, "read_defaults", read_defaults)
        yield rig


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The text of each warning of a conversion."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == convert.__name__ and record.levelno == logging.WARNING
    ]


def failed_words(media_id: str, error: str, pair: str = "PDF to Text") -> str:
    return (
        f"media conversion: the preset summarise has a file that was not converted: media {media_id}, {pair}: {error}"
    )


async def convert_in(rig: Rig, media_id: str, *, nested: bool, line: ConversionLine = TO_TEXT) -> None:
    """Convert the file outside any run or, where ``nested``, in the run of a tool."""
    if not nested:
        await rig.convert(media_id, line=line)
        return

    @rig.app.tools.tool(force=True)
    async def place() -> str:
        """Convert the file."""
        await rig.convert(media_id, line=line)
        return "went on"

    with state_context(StateContext(door="api:tools", candidates=None, thread=None)):
        assert await rig.app.tools.run_tool("place", {}) == "went on"


def run_error(rig: Rig, *, nested: bool) -> str:
    """The error of the one conversion, on the row of its own run or on its entry of the run it was made in."""
    [end] = rig.runs.terminals
    if not nested:
        assert end["outcome"] == "error"
        return end["error"]
    [entry] = end["calls"]
    assert (end["outcome"], entry["name"], entry["ok"]) == ("success", "reader", False)
    return entry["error"]
