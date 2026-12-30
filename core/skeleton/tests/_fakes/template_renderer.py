"""A resource manager's template render surface: ``render_templated_text`` and its cache keys."""

from __future__ import annotations

from tai42_contract.template import TemplatedText, TemplateNotFoundError

from tai42_skeleton.template.stored_uses import TextHolder


def inline_templated_text(text: TemplatedText) -> str:
    """The inline body of ``text``, for a renderer fake that resolves nothing stored.

    A stored-``id`` templated text carries ``content is None``, and such a fake cannot
    read that resource; the empty string is the render of a present-but-empty INLINE
    body, so the stored shape fails here instead of passing for an empty render.
    ``AssertionError`` sits outside the render-failure types the condition doors convert
    into a refusal, so it surfaces as a test failure rather than a plausible deny.
    """
    if text.content is None:
        raise AssertionError(f"this renderer fake resolves no stored resource: {text!r}")
    return text.content


class FakeTemplateRenderer:
    """Renders inline ``content`` to itself and keeps every text it is asked to render, in order.

    With ``stored``, a stored ``id`` renders to its entry there, read at render time, and an id
    missing from it raises the real manager's ``TemplateNotFoundError``. Without ``stored`` a stored
    ``id`` fails the test, as ``inline_templated_text`` does, instead of rendering as a refusal.
    ``holders`` is the principal each held text was rendered as, in order.
    """

    generation = 0
    epoch = 1

    def __init__(self, stored: dict[str, str] | None = None, *, cache_enabled: bool = True) -> None:
        self.stored = stored
        self.cache_enabled = cache_enabled
        self.rendered: list[TemplatedText] = []
        self.holders: list[str] = []

    async def render_held_text(self, text: TemplatedText, holder: TextHolder) -> str:
        self.holders.append(await holder())
        return await self.render_templated_text(text)

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        self.rendered.append(text)
        if text.id is None or self.stored is None:
            return inline_templated_text(text)
        if text.id not in self.stored:
            raise TemplateNotFoundError(
                f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
            )
        return self.stored[text.id]
