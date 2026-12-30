"""The render state a resource manager keeps from storage, and its eviction.

Five caches feed a render: stored templates compiled by id (a TTL/LRU cache when the settings
give it a positive size and TTL), inline sources compiled once by content, ids storage answered
"not found" for, the engine's own cache of ``{% include %}``/``{% extends %}`` targets (each kept
the same TTL, or for the render that loaded it where the settings cache nothing), and the literal
dependency names of each stored template parsed. :class:`RenderCache` owns all five and
drops what a store write made stale — one id, everything under a prefix, or everything.
"""

import logging
import time
import weakref
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import NamedTuple

from jinja2 import Environment, meta, nodes
from jinja2 import Template as JinjaTemplate
from tai42_contract.template import TemplateBodyError, TemplateNotFoundError
from tai42_kit.template.path_guard import UnsafeTemplatePathError, safe_template_path
from tai42_kit.utils.async_cache import AsyncCache

from tai42_skeleton.template.absent_ids import AbsentTemplateIds
from tai42_skeleton.template.dependency_names import DependencyNames
from tai42_skeleton.template.settings import TemplateCacheSettings

logger = logging.getLogger(__name__)

#: A loaded source as the engine takes it from a loader: its text, no file name, and whether it is still fresh.
type TimedSource = tuple[str, None, Callable[[], bool]]

_RENDER_BEGAN: ContextVar[float | None] = ContextVar("tai42_render_began", default=None)


@contextmanager
def render_began_now() -> Iterator[None]:
    """A block that is one render: a dependency kept fresh as it begins stays fresh to its end."""
    token = _RENDER_BEGAN.set(time.monotonic())
    try:
        yield
    finally:
        _RENDER_BEGAN.reset(token)


def _render_time() -> float:
    began = _RENDER_BEGAN.get()
    return time.monotonic() if began is None else began


class TemplateReferences(NamedTuple):
    """The templates a source includes, extends or imports.

    ``literal`` holds the store key of every template named by a literal (a name the path guard
    refuses names no stored template); ``computed`` says a name is also given by an expression,
    known only at render.
    """

    literal: frozenset[str]
    computed: bool


class CompiledTemplate(NamedTuple):
    """A compiled template and the templates it includes, extends or imports."""

    template: JinjaTemplate
    references: TemplateReferences


class CompiledCacheInfo(NamedTuple):
    """How many compiled templates the cache holds now, and its bound (``None`` when unbounded)."""

    currsize: int
    maxsize: int | None


def _store_key(name: str) -> str | None:
    try:
        return safe_template_path(name)
    except UnsafeTemplatePathError:
        return None


def _references(ast: nodes.Template) -> TemplateReferences:
    names = list(meta.find_referenced_templates(ast))
    keys = {_store_key(name) for name in names if name is not None}
    return TemplateReferences(frozenset(key for key in keys if key is not None), None in names)


def source_references(env: Environment, source: str) -> TemplateReferences:
    """The templates ``source`` includes, extends or imports, parsed in ``env``.

    A source that does not parse is the author's body fault
    (:class:`~tai42_contract.template.TemplateBodyError`).
    """
    try:
        return _references(env.parse(source))
    except Exception as exc:
        raise TemplateBodyError(str(exc)) from exc


def compile_source(env: Environment, source: str) -> CompiledTemplate:
    """Compile ``source`` in ``env``.

    Compiling reads nothing, so every fault it raises is the author's body fault
    (:class:`~tai42_contract.template.TemplateBodyError`).
    """
    try:
        ast = env.parse(source)
        return CompiledTemplate(env.from_string(ast), _references(ast))
    except Exception as exc:
        raise TemplateBodyError(str(exc)) from exc


class RenderCache:
    """Compiled stored and inline templates, remembered absent ids, engine-cached dependencies and dependency names.

    ``env`` compiles every source and holds the engine's dependency cache; ``load`` reads a stored
    template's text by id, raising ``FileNotFoundError`` when it is not stored; ``settings`` bound
    the caches. A source that does not parse raises
    :class:`~tai42_contract.template.TemplateBodyError`; an id that is not stored raises
    :class:`~tai42_contract.template.TemplateNotFoundError`.
    """

    def __init__(self, env: Environment, load: Callable[[str], Awaitable[str]], settings: TemplateCacheSettings):
        """Build the caches from ``settings``; the compiled-template cache is off without a positive size and TTL."""
        self._env = env
        self._load = load

        # Compile-once cache for INLINE (content) templates. The stored-template
        # path is cached by id via ``_compiled``; without this an inline
        # condition/expr (e.g. a hook rendered on every fire) is re-parsed on
        # every render.
        self.inline: Callable[[str], CompiledTemplate] = lru_cache(maxsize=settings.max_size)(self._compile)
        # Parse-only references of a source that is not stored (yet), such as a text a write checks.
        self.references: Callable[[str], TemplateReferences] = lru_cache(maxsize=settings.max_size)(
            self._source_references
        )

        # Only cache if we have BOTH storage space (>0) AND retention time (>0).
        # If ttl is 0, items expire instantly, making caching useless.
        self.enabled = (settings.max_size is None or settings.max_size > 0) and (
            settings.ttl is None or settings.ttl > 0
        )
        # Seconds an engine-cached dependency stays fresh (``None``: until evicted).
        self._dependency_ttl: float | None = settings.ttl if self.enabled else 0
        # Ids storage answered "not found" for (an absent locale variant or include target), so a
        # render does not re-read them; dropped by every eviction, so a platform write is seen at once.
        self.absent = AbsentTemplateIds(ttl=settings.ttl, max_size=settings.max_size, enabled=self.enabled)
        # The names a render's use check reads ahead; a stale entry only widens or narrows that one read.
        self._names = DependencyNames(max_size=settings.max_size)
        self._compiled: AsyncCache[str, CompiledTemplate] | None = None
        if self.enabled:
            self._compiled = AsyncCache(maxsize=settings.max_size, ttl=settings.ttl)
            logger.info(f"ResourceManager initialized with cache_size={settings.max_size} ttl={settings.ttl}")
        else:
            logger.info("ResourceManager initialized with caching disabled")

    async def _fetch_and_compile(self, template_id: str) -> CompiledTemplate:
        logger.debug(f"Fetching template '{template_id}'")
        try:
            content = await self._load(template_id)
        except FileNotFoundError as exc:
            # Genuinely missing -> raise clearly. ``Storage.load`` contractually
            # raises ``FileNotFoundError`` only for absent content; present-but-
            # empty content returns "" and is a valid template that renders to
            # empty, so it must NOT be treated as missing. Logged at debug, not error:
            # the raised ``TemplateNotFoundError`` is the loud signal, and a locale-variant
            # probe walks expected misses down the fallback chain.
            logger.debug(f"Template '{template_id}' lookup failed.")
            self.absent.add(template_id)
            raise TemplateNotFoundError(f"Template '{template_id}' not found.") from exc
        compiled = self._compile(content)
        self._names.remember(template_id, compiled.references.literal)
        return compiled

    def _compile(self, source: str) -> CompiledTemplate:
        """Compile ``source`` in the manager's environment."""
        return compile_source(self._env, source)

    def _source_references(self, source: str) -> TemplateReferences:
        return source_references(self._env, source)

    def dependencies_of(self, name: str, source: str) -> frozenset[str]:
        """The store keys of the templates the stored template ``name`` whose text is ``source`` names by a literal.

        A source that cannot be parsed is the author's body fault, as it is when the render reaches it.
        """
        try:
            names = _references(self._env.parse(source, name=name)).literal
        except Exception as exc:
            raise TemplateBodyError(str(exc)) from exc
        self._names.remember(name, names)
        return names

    def closure(self, roots: frozenset[str]) -> frozenset[str]:
        """``roots`` and every stored template they reach by a literal name, as far as the parsed sources name them."""
        return self._names.closure(roots)

    def dependency(self, source: str) -> TimedSource:
        """``source``, a dependency the current render loaded, as the engine's loader answers it with its freshness.

        The engine asks the freshness before it serves its compiled entry again, and loads one no longer
        fresh anew. A render judges it, and dates what it loads, by the moment the render began: a
        dependency it loaded serves it to its end whatever the TTL, and no render serves a text
        older than the TTL.
        """
        ttl, loaded = self._dependency_ttl, _render_time()
        return source, None, lambda: ttl is None or _render_time() <= loaded + ttl

    def has_dependency(self, name: str) -> bool:
        """Whether the engine holds the dependency ``name`` compiled and fresh: a render resolves it without a read."""
        cache, loader = self._env.cache, self._env.loader
        if cache is None or loader is None:
            return False
        # The engine keys each entry ``(weakref.ref(loader), name)``, as the eviction below reads it.
        kept = cache.get((weakref.ref(loader), name))
        return kept is not None and kept.is_up_to_date

    async def compiled(self, template_id: str) -> CompiledTemplate:
        """The compiled template ``template_id``; a not-found answer is remembered and raised again without a read.

        Only a not-found answer is remembered: a storage error raises as it is, every time.
        """
        if template_id in self.absent:
            raise TemplateNotFoundError(f"Template '{template_id}' not found.")
        if self._compiled is None:
            return await self._fetch_and_compile(template_id)
        return await self._compiled.get_or_load(template_id, lambda: self._fetch_and_compile(template_id))

    def _evict_engine_cache(self, matches: Callable[[str], bool]) -> None:
        """Drop every engine-cached dependency template whose name ``matches``.

        ``{% include %}`` and ``{% extends %}`` resolve their target through the
        loader into the engine's own template cache, keyed by name and separate
        from the compiled-template cache keyed by id. A target re-uploaded under
        the same name stays served from this cache until its TTL ends unless its
        entry is dropped when the source changes. Removing the matching entries here
        makes the next render reload the new source. A top-level render compiles via
        ``from_string`` and never populates this cache, so only dependency entries
        are affected.

        The engine cache is always present (independent of the compiled-template
        cache), so this runs regardless of whether compiled caching is enabled.
        """
        cache = self._env.cache
        if cache is None:
            return
        # The engine keys each entry ``(weakref.ref(loader), name)``; match on the
        # name and delete the live entries that match.
        for key in list(cache.keys()):
            if matches(key[1]):
                del cache[key]

    def clear(self) -> None:
        """Drop every compiled template, engine-cached dependency, remembered absent id and dependency name kept.

        The compiled-template clear is a no-op when that cache is off; the engine's
        dependency cache (``{% include %}``/``{% extends %}`` targets) is always
        present and is cleared whole, so no re-uploaded dependency is served stale.
        """
        if self._compiled is not None:
            self._compiled.clear()
            logger.info("ResourceManager cache cleared.")
        if self._env.cache is not None:
            self._env.cache.clear()
        self.absent.forget(lambda _template_id: True)
        self._names.forget(lambda _template_id: True)

    def evict(self, template_id: str) -> None:
        """Drop ``template_id`` from the compiled cache, the engine cache, the absent ids and the dependency names.

        Idempotent — an already-absent key is a no-op; the compiled-cache drop is a no-op
        when caching is off while the engine-cache drop always runs.
        """
        if self._compiled is not None:
            self._compiled.invalidate(template_id)
        self._evict_engine_cache(lambda name: name == template_id)
        self.absent.forget(lambda tracked: tracked == template_id)
        self._names.forget(lambda tracked: tracked == template_id)

    def evict_prefix(self, prefix: str) -> None:
        """Drop every id under ``prefix`` from the compiled cache, the engine cache, the absent ids and the names."""
        self._evict_engine_cache(lambda name: name.startswith(prefix))
        self.absent.forget(lambda tracked: tracked.startswith(prefix))
        self._names.forget(lambda tracked: tracked.startswith(prefix))
        if self._compiled is not None:
            self._compiled.evict(lambda template_id: template_id.startswith(prefix))

    def info(self) -> CompiledCacheInfo | None:
        """The compiled-template cache's live size and bound, or ``None`` when caching is disabled."""
        if self._compiled is None:
            return None
        return CompiledCacheInfo(currsize=self._compiled.currsize, maxsize=self._compiled.maxsize)
