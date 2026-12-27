"""A turn's credentials placed on one hold, its engine played on the relay by the test."""

from __future__ import annotations

import asyncio
import io
import tarfile
from collections.abc import Callable, Coroutine, Mapping, Sequence
from typing import Any

from pydantic import SecretStr
from tai42_contract.agent_kinds import ConnectionEntry
from tai42_contract.connectors.models import ResolvedConnection

from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import AttachFrame, HelloFrame, TakenFrame
from tai42_agents.claude_code.kind.credentials import place_credentials
from tai42_agents.claude_code.kind.delivery import Delivery, DeliveryActs
from tai42_agents.claude_code.kind.home import SessionHome
from tai42_agents.claude_code.kind.relay import RelaySettings

from ._kind_engine import LOOK, read, send
from ._session_runtime_fake import HOME_READ, SESSION_HOME, ExecCall, FakeExecHandle, FakeSessionRuntime
from ._waits import DEADLINE_SECONDS


async def _unused(*_: Any) -> Any:
    raise AssertionError("no act is the placing's")


class Hold:
    """One hold, and the engine the test plays on its relay."""

    def __init__(
        self, credentials: Mapping[str, SecretStr | ResolvedConnection], entries: Sequence[ConnectionEntry]
    ) -> None:
        self.runtime = FakeSessionRuntime(credentials=credentials, connection_entries=entries)
        self.reported: list[str] = []
        self.session_home = SessionHome()
        self.delivery = Delivery(
            self.runtime,
            DeliveryActs(
                act=_unused,
                fail=_unused,
                engine_gone=self._report,
                relays_failed=self._relays_failed,
                relay_killed=_unused,
                act_failed=_unused,
            ),
        )

    async def _report(self, _: object, message: str) -> None:
        self.reported.append(message)

    async def _relays_failed(self, _: object, code: ErrorCode, message: str) -> None:
        self.reported.append(message)

    async def opened(self) -> FakeExecHandle:
        attach = AttachFrame(acknowledged=None, turn=None, asks=[], held=[])
        settings = RelaySettings(frame_max_bytes=10_000, exec_output_bytes=50_000, exec_timeout_seconds=60)
        opening = asyncio.create_task(self.delivery.open(attach, settings, home=SESSION_HOME))
        handle = await asyncio.wait_for(self.runtime.sandbox.started.get(), DEADLINE_SECONDS)
        send(handle, HelloFrame(engine_id="life", sdk_version="1", state="idle", unanswered=[]))
        await opening
        assert (await read(handle))["type"] == "attach"
        return handle

    async def placed(self) -> tuple[dict[str, str], dict[str, Any]]:
        """Place with an engine that takes the frame; the files written, and the frame."""
        handle = await self.opened()
        placing = asyncio.create_task(place_credentials(self.runtime, self.delivery, self.session_home))
        frame = await read(handle)
        send(handle, TakenFrame(id=frame.pop("id")))
        await asyncio.wait_for(placing, DEADLINE_SECONDS)
        return self.files(), frame

    def write(self) -> ExecCall:
        """The placing's one exec beside its read of the home."""
        read_home, call = [call for call in self.runtime.sandbox.execs if call.argv != LOOK]
        assert read_home.argv == HOME_READ
        return call

    def files(self) -> dict[str, str]:
        call = self.write()
        with tarfile.open(fileobj=io.BytesIO(call.stdin or b"")) as tar:
            contents = {member.name: tar.extractfile(member) for member in tar}
        return {name: content.read().decode() for name, content in contents.items() if content is not None}


def run(
    credentials: Mapping[str, SecretStr | ResolvedConnection],
    scenario: Callable[[Hold], Coroutine[Any, Any, None]],
    entries: Sequence[ConnectionEntry] = (),
) -> None:
    async def main() -> None:
        hold = Hold(credentials, entries)
        try:
            await scenario(hold)
        finally:
            await hold.delivery.close()

    asyncio.run(main())
