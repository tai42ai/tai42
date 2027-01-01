"""Files converted in a session's turn over the sessions' real stores: stored files, a converting tool and its runs.

The tool is the default of PDF to Text in its list, before the one a new database has; what it answers is the
test's. Each call of the turn's conversion is kept beside running.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import pytest
from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.media_formats import ConversionLine, MediaConversionDeclare
from tai42_contract.sessions import SessionInput
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import ConversionOutcome, InboundMediaMeta, InboundMediaMetaStore
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.interactions.media_claims import MediaClaimed, claim_media, settle_media_claim
from tai42_skeleton.media_formats.convert import ConvertingPlace, convert_files
from tai42_skeleton.media_formats.store import declare_conversion, remove_conversion
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import turn_conversion

from .._fakes.memory_storage import InMemoryBytesStorage
from ..media_formats._converting import PDF, TEXT, TO_TEXT, store_file
from .conftest import SESSIONS_DOOR, SessionWorld, conversations_on_the_real_redis

#: The principal every act of a session's world is.
PRINCIPAL = DEPLOYMENT_IDENTITY.principal or "deployment"


@dataclass(frozen=True)
class ConvertCall:
    """One call of the turn's conversion: its place, its lines, the place's owner, the files and who it ran as."""

    place: ConvertingPlace
    lines: list[ConversionLine]
    owner: str
    media_ids: list[str]
    principal: str | None


async def _the_text(_source: str) -> str:
    return "the text"


@dataclass
class Converting:
    """A session's world whose agent converts PDF to Text: its files, its tool ``tool`` and each conversion call.

    ``tools`` holds each tool served with the owner of its list, ``ran`` the source and the principal of each run the
    tool began, ``answer`` what it does with the source.
    """

    world: SessionWorld
    files: InboundMediaMetaStore
    stored: InMemoryBytesStorage
    agent: str
    tool: str
    tools: dict[str, str | None] = field(default_factory=dict[str, str | None])
    ran: list[tuple[str, str | None]] = field(default_factory=list[tuple[str, str | None]])
    calls: list[ConvertCall] = field(default_factory=list[ConvertCall])
    answer: Callable[[str], Awaitable[str]] = _the_text

    async def serve(self, tool: str, owner: str | None) -> None:
        """Serve a tool named ``tool``, the default of PDF to Text in the list of ``owner``, everyone's for ``None``."""

        async def reads_source(source: str) -> str:
            """Read the source."""
            self.ran.append((source, acting_principal()))
            return await self.answer(source)

        tai42_app.tools.tool(force=True, name=tool)(reads_source)
        self.tools[tool] = owner
        declared = MediaConversionDeclare(from_format=PDF, to_format=TEXT, tool=tool, make_default=True)
        assert await declare_conversion(owner, declared, file_argument="source", declared_by=owner or PRINCIPAL)

    async def upload(self) -> str:
        """A PDF the deployment's principal uploaded and has sent nowhere yet."""
        media_id = uuid.uuid4().hex + uuid.uuid4().hex[:11]
        await store_file(self.files, self.stored, media_id, filename="report.pdf", pending_of=PRINCIPAL)
        return media_id

    async def held_by_a_hook(self) -> str:
        """A PDF the hook ``beacon`` holds, which a start program and a state binding may add."""
        media_id = await self.upload()
        claimed = await claim_media(media_id, kind="hook", record_id="beacon", principal=PRINCIPAL)
        assert claimed is MediaClaimed.MADE
        await settle_media_claim(media_id, kind="hook", record_id="beacon")
        return media_id

    async def meta(self, media_id: str) -> InboundMediaMeta:
        """The file's stored record."""
        meta = await self.files.get(media_id)
        assert meta is not None
        return meta

    async def outcome(self, media_id: str) -> ConversionOutcome | None:
        """What the file's record holds for Text."""
        return (await self.meta(media_id)).converted.get(TEXT)

    async def result(self, media_id: str) -> bytes:
        """The bytes of the file's result."""
        outcome = await self.outcome(media_id)
        assert outcome is not None, "the file has no outcome"
        assert outcome.media_id is not None, outcome.error
        return self.stored.items[(await self.meta(outcome.media_id)).storage_path]

    async def send(self, session_id: str, *media_ids: str, text: str = "see the file") -> dict[str, object]:
        """An input naming the files, sent through the ``api:sessions`` door."""
        with state_context(SESSIONS_DOOR):
            return await deliver_input(session_id, SessionInput(text=text, attachments=list(media_ids)))

    async def runs(self, tool: str | None = None) -> list[tuple[str, str | None, str]]:
        """The door, the principal and the outcome of each run of the tool, in the order begun."""
        async with skeleton_transaction() as conn:
            cursor = await conn.execute(
                "SELECT door, principal, outcome FROM run_index WHERE tool_name = %s ORDER BY started_at",
                (tool or self.tool,),
            )
            return [(str(door), principal, str(outcome)) for door, principal, outcome in await cursor.fetchall()]


@asynccontextmanager
async def converting_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Converting]:
    """``world`` with an agent of the deployment's that converts PDF to Text by the tool in everyone's list."""
    stored = InMemoryBytesStorage()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", stored)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)
    conversations_on_the_real_redis(monkeypatch)
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    converting = Converting(
        world=world,
        files=get_conversations_manager().media_meta,
        stored=stored,
        agent=await world._agent(conversions=[TO_TEXT]),
        tool=f"reader_{uuid.uuid4().hex[:8]}",
    )

    async def noted(
        place: ConvertingPlace, lines: Sequence[ConversionLine], owner: str, media_ids: Collection[str]
    ) -> frozenset[str]:
        converting.calls.append(ConvertCall(place, list(lines), owner, list(media_ids), acting_principal()))
        return await convert_files(place, lines, owner, media_ids)

    monkeypatch.setattr(turn_conversion, "convert_files", noted)
    await converting.serve(converting.tool, None)
    try:
        yield converting
    finally:
        for tool, owner in converting.tools.items():
            tai42_app.tools.remove_tool(tool)
            await remove_conversion(owner, PDF, TEXT, tool)
        async with skeleton_transaction() as conn:
            await conn.execute("DELETE FROM run_index WHERE tool_name = ANY(%s)", (list(converting.tools),))


__all__ = ["PRINCIPAL", "ConvertCall", "Converting", "converting_world"]
