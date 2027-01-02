"""Embedding models that answer from recordings, on the four hooks of LangChain's ``Embeddings``."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from langchain_core.embeddings import Embeddings

from tai42_kit.llm._vendor_class import with_hooks
from tai42_kit.llm.model_label import model_label
from tai42_kit.llm.replay._calls import ReplayCall, ReplayCalls, active_replay
from tai42_kit.llm.replay._key import embedding_projection

if TYPE_CHECKING:

    class _Embeddings(Embeddings):
        """``Embeddings`` as vendors implement it: each hook takes the vendor's own call keywords."""

        def embed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]: ...
        def embed_query(self, text: str, **kwargs: Any) -> list[float]: ...
        async def aembed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]: ...
        async def aembed_query(self, text: str, **kwargs: Any) -> list[float]: ...
else:
    # The vendor class supplies the base at runtime.
    _Embeddings = object

SettingPath = tuple[str, ...]
"""A field of the vendor's class, then the keys inside it."""


class ReplayEmbeddingsMixin(_Embeddings):
    """The embedding hooks of a vendor model, answered from recordings."""

    _replay: ClassVar[ReplayCalls]
    _shaped_by: ClassVar[tuple[SettingPath, ...]]

    def embed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        """The recorded vectors of ``texts``."""
        call, kept = self._open("documents", texts, kwargs)
        return _record(call, super().embed_documents(texts, **kwargs)) if kept is None else kept

    async def aembed_documents(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        """The recorded vectors of ``texts``."""
        call, kept = self._open("documents", texts, kwargs)
        return _record(call, await super().aembed_documents(texts, **kwargs)) if kept is None else kept

    def embed_query(self, text: str, **kwargs: Any) -> list[float]:
        """The recorded vector of ``text``."""
        call, kept = self._open("query", [text], kwargs)
        return (_record(call, [super().embed_query(text, **kwargs)]) if kept is None else kept)[0]

    async def aembed_query(self, text: str, **kwargs: Any) -> list[float]:
        """The recorded vector of ``text``."""
        call, kept = self._open("query", [text], kwargs)
        return (_record(call, [await super().aembed_query(text, **kwargs)]) if kept is None else kept)[0]

    def _open(
        self, op: Literal["documents", "query"], texts: list[str], kwargs: dict[str, Any]
    ) -> tuple[ReplayCall, list[list[float]] | None]:
        """The call, and the vectors recorded for it; ``None`` where none are."""
        call = self._replay.open(embedding_projection(model_label(self), op, texts, kwargs, self._shape()))
        return call, None if call.recorded is None else call.recorded["vectors"]

    def _shape(self) -> dict[str, Any]:
        values = {".".join(path): _setting(self, path) for path in self._shaped_by}
        return {name: value for name, value in values.items() if value is not None}


def _record(call: ReplayCall, vectors: list[list[float]]) -> list[list[float]]:
    """Record the live ``vectors``; those to answer with."""
    return call.record({"vectors": vectors})["vectors"]


def _setting(model: Embeddings, path: SettingPath) -> Any | None:
    # A release of the vendor's package without the field cannot have it set.
    value = getattr(model, path[0], None)
    for name in path[1:]:
        value = value.get(name) if isinstance(value, Mapping) else None
    # JSON has no set.
    return sorted(value) if isinstance(value, set | frozenset) else value


def replay_embeddings_class[E: Embeddings](vendor: type[E], shaped_by: tuple[SettingPath, ...] = ()) -> type[E]:
    """The class to build ``vendor`` models from: ``vendor`` itself unless a replay mode is on.

    ``shaped_by`` names the vendor's settings that change the vectors of the same text; they are part of
    what identifies a call.
    """
    replay = active_replay()
    if replay is None:
        return vendor
    return with_hooks(vendor, ReplayEmbeddingsMixin, _replay=replay, _shaped_by=shaped_by)
