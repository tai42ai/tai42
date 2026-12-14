"""A scripted transcript of Claude Code's, written where the SDK's own reader finds it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from tai42_agents.claude_code.engine.transcript import transcript_path


class ScriptedTranscript:
    """Writes one conversation's entries, each chained to the one before it.

    The file is born at the first entry. ``last`` is the entry the next one is chained to: set it to an
    earlier uuid to branch the conversation there, or to ``None`` to begin it again.
    """

    def __init__(self, workspace: Path, conversation_id: str | None = None) -> None:
        self.conversation_id = conversation_id or str(uuid4())
        self.path = transcript_path(workspace, self.conversation_id)
        self.last: str | None = None

    def user(self, text: str, *, uuid: str | None = None) -> str:
        return self.entry("user", uuid=uuid, message={"role": "user", "content": text})

    def assistant(self, text: str) -> str:
        content = [{"type": "text", "text": text}]
        return self.entry("assistant", message={"id": f"msg_{uuid4().hex}", "role": "assistant", "content": content})

    def attachment(self, kind: str, **members: Any) -> str:
        return self.entry("attachment", attachment={"type": kind, **members})

    def queued_command(self, prompt: str, *, source_uuid: str) -> str:
        """The prompt Claude Code took in while a turn ran."""
        return self.attachment("queued_command", prompt=prompt, source_uuid=source_uuid)

    def compaction(self, summary: str) -> str:
        """The boundary, a root of its own, and the summary that stands for what came before."""
        self.last = None
        self.entry("system", subtype="compact_boundary")
        return self.entry("user", isCompactSummary=True, message={"role": "user", "content": summary})

    def entry(self, kind: str, *, uuid: str | None = None, **members: Any) -> str:
        uuid = uuid or str(uuid4())
        self.unlinked({"type": kind, "uuid": uuid, "parentUuid": self.last, "isSidechain": False, **members})
        self.last = uuid
        return uuid

    def unlinked(self, members: dict[str, Any]) -> None:
        """An entry outside the chain, as ``cost-state`` is."""
        self.line(json.dumps({**members, "sessionId": self.conversation_id}, ensure_ascii=False, separators=(",", ":")))

    def line(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(f"{text}\n")
