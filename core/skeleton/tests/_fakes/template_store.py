"""A resource manager's template store doors, answering fixed content and keeping each write."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager

from tai42_contract.template import TemplatedText


class RecordingTemplateStore:
    """Answers every fetch, schema read and render with fixed text naming its input, and keeps
    each upload, each delete (inside its ``standing`` hold) and whether the cache was cleared."""

    def __init__(self) -> None:
        self.uploaded: dict[str, str] = {}
        self.deleted: list[str] = []
        self.cleared = False

    async def fetch_template(self, template_id: str) -> str:
        return f"content of {template_id}"

    async def get_template_schema(self, content: str | None = None, template_id: str | None = None) -> dict:
        return {"vars": ["name"]}

    async def upload_template(self, path: str, content: str) -> None:
        self.uploaded[path] = content

    def literal_includes(self, content: str) -> frozenset[str]:
        return frozenset()

    async def delete_template(self, path: str, *, standing: AbstractAsyncContextManager[object]) -> None:
        async with standing:
            self.deleted.append(path)

    async def delete_template_dir(
        self, path: str, ids: list[str], *, standing: AbstractAsyncContextManager[object]
    ) -> None:
        async with standing:
            self.deleted.append(path)

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        return f"rendered:{text.id or text.content}:{text.kwargs}"

    def clear_cache(self) -> None:
        self.cleared = True
