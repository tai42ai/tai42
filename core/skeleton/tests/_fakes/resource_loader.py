"""A resource manager's file load and render, answering what the test scripts."""

from __future__ import annotations

from tai42_contract.template import TemplatedText

from tai42_skeleton.template.media import MediaBlock


class ScriptedResourceLoader:
    """Every load answers ``loaded`` (or raises ``raise_exc``) and every render answers
    ``rendered``; each load keeps its source and each render its content and kwargs."""

    def __init__(
        self,
        *,
        loaded: str | MediaBlock = "",
        rendered: str = "",
        raise_exc: Exception | None = None,
    ) -> None:
        self.load_calls: list[str] = []
        self.render_calls: list[tuple[str | None, dict | None]] = []
        self._loaded = loaded
        self._rendered = rendered
        self._raise = raise_exc

    async def load_file(self, source: str) -> str | MediaBlock:
        self.load_calls.append(source)
        if self._raise is not None:
            raise self._raise
        return self._loaded

    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        self.render_calls.append((text.content, text.kwargs))
        return self._rendered
