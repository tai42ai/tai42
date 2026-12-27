"""The conversation record store's side of the languages runs stated, held in memory."""

from __future__ import annotations


class StatedLanguages:
    """What each thread's run stated; nothing until a test puts it in ``by_thread``."""

    def __init__(self) -> None:
        self.by_thread: dict[str, str] = {}

    async def get_thread_locale(self, thread_id: str) -> str | None:
        return self.by_thread.get(thread_id)
