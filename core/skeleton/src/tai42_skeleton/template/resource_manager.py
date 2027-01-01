"""Fetch, render, schema-infer, and cache stored (and inline) templates.

:class:`ResourceManager` is the resource feature's one entry point. It renders here, in the
sandboxed engine whose ``{% include %}``/``{% extends %}`` dependencies load on the loop that
awaits the render, and composes the rest: the render caches and their eviction
(:mod:`~tai42_skeleton.template.render_cache`), the subject's locale
(:mod:`~tai42_skeleton.template.render_locale`), content and image loading
(:mod:`~tai42_skeleton.template.sources`), store writes and deletes
(:mod:`~tai42_skeleton.template.store_writes`) and input-schema inference
(:mod:`~tai42_skeleton.template.input_schema`).
"""

import asyncio
import contextvars
import itertools
import threading
from collections.abc import Awaitable, Callable, Collection, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, contextmanager
from typing import Any

from jinja2 import TemplateNotFound
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.storage import Storage
from tai42_contract.template import (
    ImageReference,
    TemplateBodyError,
    TemplatedText,
    TemplateEviction,
    TemplateNotFoundError,
    TemplateNotTextError,
    TemplateRenderError,
)
from tai42_contract.tools import ReferenceHolder
from tai42_kit.media import MediaBlock
from tai42_kit.template.path_guard import UnsafeTemplatePathError, safe_template_path
from tai42_kit.utils.single_flight import SingleFlight

from tai42_skeleton.template.dependency_preload import DependencyPreload
from tai42_skeleton.template.errors import IncludeNotFoundError, NoStorageProviderError
from tai42_skeleton.template.include_checks import IncludeChecks
from tai42_skeleton.template.include_reach import roots_reaching_each
from tai42_skeleton.template.input_schema import template_input_schema, undeclared_variables
from tai42_skeleton.template.reads import record_template_read
from tai42_skeleton.template.render_cache import (
    CompiledCacheInfo,
    CompiledTemplate,
    RenderCache,
    TemplateReferences,
    TimedSource,
    render_began_now,
)
from tai42_skeleton.template.render_engine import render_engine
from tai42_skeleton.template.render_locale import (
    StoredIdsStartingWith,
    compiled_for_locale,
    locale_variant_ids,
    stored_variants,
    with_locale,
)
from tai42_skeleton.template.settings import template_cache_settings
from tai42_skeleton.template.sources import DeploymentMediaId, LoadServedMedia, SourceLoader
from tai42_skeleton.template.store_writes import HeldAlone, StoreWrites
from tai42_skeleton.template.stored_uses import StoredUses, StoredUsesOf, TextHolder, source_holder

#: The process-wide source of :attr:`ResourceManager.epoch`: never reset, so every manager built in
#: this process (at boot or after a reload) carries a value no earlier manager had.
_EPOCHS = itertools.count(1)


def _guarded_id(template_id: str) -> str:
    """``template_id`` when it is a canonical store key; an id the path guard refuses names no stored template."""
    try:
        return safe_template_path(template_id)
    except UnsafeTemplatePathError as exc:
        raise TemplateNotFoundError(str(exc)) from exc


def _refusal(template_id: str | None, exc: TemplateRenderError, *, rendering: bool) -> TemplateRenderError:
    """``exc`` reworded as the author-facing refusal of the text it was raised for.

    ``template_id`` is the text's stored id, ``None`` for inline content; ``rendering`` says the
    stored text was fetched and compiled and its render had begun, so ``exc`` came from the render
    (its includes and their loads included). A stored id that yields no template text "could not be fetched"; a
    stored text that does not parse (a :class:`TemplateBodyError` before the render) or does not
    render "could not be rendered"; an inline body "is not a renderable template"; ``exc``'s own
    message closes it.
    """
    if template_id is None:
        predicate = f"is not a renderable template: {exc}"
    elif rendering or isinstance(exc, TemplateBodyError):
        predicate = f"references stored id {template_id!r}, which could not be rendered: {exc}"
    else:
        predicate = f"references stored id {template_id!r}, which could not be fetched: {exc}"
    if isinstance(exc, IncludeNotFoundError):
        return IncludeNotFoundError(predicate, exc.include_id)
    return type(exc)(predicate)


class ResourceManager:
    """Fetch, render, schema-infer, and cache stored (and inline) templates, guarded and locale-aware.

    ``epoch`` identifies this manager among every manager the process builds; ``generation`` counts
    its local cache evictions. A cache of renders made through a manager keys on both, so a rebuilt
    manager or an evicted stored template re-renders. Every eviction seam ends by calling
    ``on_evicted`` with what it dropped, after every cache of the manager is dropped.

    Every stored id a render, a fetch, a schema read or a source load reads is checked by a
    :class:`StoredUses` from ``stored_uses`` first, before any cache or shared read answers it: its
    check raises ``FileNotFoundError`` for an id the reader may not use, which then answers as one
    not stored, and is never remembered absent. What a stored text includes by a literal name is
    checked as that text's owner's (:class:`IncludeChecks`), and what a text a record holds names as
    the record's owner's (:meth:`render_held_text`), a source a record holds too
    (:func:`~tai42_skeleton.template.stored_uses.sources_held`). A render reads, before its first check,
    what the checks of its locale probes and of the closure they name by literal names need in one
    read, and once its dependencies are loaded the part of that closure not read yet in one more.
    """

    def __init__(
        self,
        provider: Storage | None,
        *,
        on_evicted: Callable[[TemplateEviction], None],
        held_templates: Callable[[], Awaitable[dict[str, list[ReferenceHolder]]]],
        held_alone: HeldAlone,
        stored_uses: StoredUsesOf,
        deployment_media_id: DeploymentMediaId,
        load_served_media: LoadServedMedia,
        stored_ids_starting_with: StoredIdsStartingWith | None = None,
    ):
        """Wire the sandboxed Jinja environment and the render caches from settings.

        ``provider`` is the Storage backend, or ``None`` when none is registered; ``on_evicted``
        receives every eviction this manager applies; ``held_templates`` answers every held stored
        id with its holders, the check every delete reads first, walked forward from the held ids and
        their stored language variants (:meth:`roots_reaching_each`), never reading the ids the check
        judges first; ``held_alone`` answers the holders that hold a deleted id alone;
        ``stored_uses`` starts the use check of one render or one read of a stored id as a source, given
        the holder of the text rendered or the source read where a record holds it;
        ``deployment_media_id`` names the media a source serves on this deployment, ``None`` for any
        other source, and ``load_served_media`` reads that media;
        ``stored_ids_starting_with`` reads the stored ids the variants are found among, without which a
        delete raises while any stored id is held.
        """
        self._provider = provider
        self._on_evicted = on_evicted
        self._held_templates = held_templates
        self._held_alone = held_alone
        self._stored_uses = stored_uses
        self._stored_ids_starting_with = stored_ids_starting_with
        self.epoch: int = next(_EPOCHS)
        self.generation: int = 0
        self._env = render_engine(self._cached_loader, self._check_dependency, self._dependency_loaded)

        # The render a rendering thread runs, with the loop that drives it, the dependencies
        # loaded before it began and the use check of its stored ids: any other
        # {% include %}/{% extends %} dependency loads on that loop, through its pooled storage
        # client. ``loader_fault`` holds the exception the loader let through during the current
        # render, which is never the author's.
        self._render_loop = threading.local()
        self._loads_in_flight: SingleFlight[str, str] = SingleFlight()
        # Renders run on threads of their own, never the loop's default pool: a render waits on a
        # dependency load, and a load may itself need a default-pool thread (a storage driver's
        # ``to_thread``), so renders holding every default thread would wait forever. Sized like the
        # default pool; idle threads end at interpreter exit.
        self._render_threads = ThreadPoolExecutor(thread_name_prefix="template-render")
        # The preloads of the renders in progress: every eviction drops its ids from each, so a
        # render reads an evicted dependency fresh instead of compiling the text read before.
        # Mutated from every job's loop, one set operation at a time; a render thread reads a preload by single
        # dict lookups.
        self._preloads: set[DependencyPreload] = set()

        self._render_cache = RenderCache(self._env, self._load_by_id, template_cache_settings())
        self._sources = SourceLoader(lambda: self.provider, self._check_source, deployment_media_id, load_served_media)
        self._store_writes = StoreWrites(
            lambda: self.provider,
            held_templates=self._held_templates,
            roots_reaching_each=self.roots_reaching_each,
            stored_variants=lambda template_ids: stored_variants(template_ids, self._ids_starting_with),
            held_alone=self._held_alone,
            evict_id=self.evict_compiled,
            evict_dir=self.evict_dir,
        )

    @property
    def cache_enabled(self) -> bool:
        """Whether this manager caches compiled templates (a positive size and TTL)."""
        return self._render_cache.enabled

    @property
    def has_provider(self) -> bool:
        """Whether a Storage provider is registered, so stored resources exist to read."""
        return self._provider is not None

    @property
    def provider(self) -> Storage:
        """The active Storage provider; :class:`NoStorageProviderError` when none is registered.

        The skeleton ships no backend (dead by default): an unconfigured manager
        must never silently no-op, so every use that needs storage raises here.
        """
        if self._provider is None:
            raise NoStorageProviderError
        return self._provider

    async def _ids_starting_with(self, prefixes: Collection[str]) -> list[str]:
        if self._stored_ids_starting_with is None:
            raise RuntimeError("a delete reads the held texts' language variants, and this manager has no read of them")
        return await self._stored_ids_starting_with(prefixes)

    @contextmanager
    def _render_scope(
        self, loop: asyncio.AbstractEventLoop, preload: DependencyPreload, includes: IncludeChecks
    ) -> Iterator[None]:
        """Mark this render thread as inside a render whose dependencies load on ``loop``.

        ``loop`` is the loop that awaits the render: the render runs on a thread of its own, and
        each {% include %}/{% extends %} dependency ``preload`` does not answer is loaded on
        ``loop`` while the thread waits for it; ``includes`` checks each dependency the render tries.
        The loader's fault mark is cleared on entry and exit, so a pooled thread never carries one
        into its next render.
        """
        self._render_loop.active = True
        self._render_loop.loop = loop
        self._render_loop.preload = preload
        self._render_loop.includes = includes
        self._render_loop.loader_fault = None
        try:
            yield
        finally:
            self._render_loop.active = False
            self._render_loop.loop = None
            self._render_loop.preload = None
            self._render_loop.includes = None
            self._render_loop.loader_fault = None

    async def _render(
        self, compiled: CompiledTemplate, context: dict[str, Any], uses: StoredUses, text_id: str | None
    ) -> str:
        """Load ``compiled``'s dependencies, then render it on a thread of its own, sorting what fails.

        ``compiled`` is the stored text ``text_id``, ``None`` for an inline one.

        The dependencies load before the render begins (:class:`DependencyPreload`); a load failure
        raises only when the render reaches that dependency. The only code other than the author's
        body that runs during the render is the loader (:meth:`_sync_loader`), which marks every
        fault it lets through: a marked exception propagates as itself. A
        :class:`TemplateRenderError` passes as raised; Jinja's ``TemplateNotFound`` for an include
        becomes :class:`~tai42_skeleton.template.errors.IncludeNotFoundError`; anything else the body raises becomes
        :class:`TemplateBodyError`.

        The preload stays registered for evictions until the render thread ends, which may be after
        a cancelled caller has stopped awaiting it.
        """
        loop = asyncio.get_running_loop()
        preload = DependencyPreload(self._render_cache, self._load_by_id)
        includes = IncludeChecks(uses, text_id, compiled.references.literal)

        def _render_on_thread() -> str:
            with self._render_scope(loop, preload, includes):
                try:
                    return compiled.template.render(**context)
                except Exception as exc:
                    if exc is self._render_loop.loader_fault or isinstance(exc, TemplateRenderError):
                        raise
                    if isinstance(exc, TemplateNotFound):
                        include_id = str(exc.name)
                        raise IncludeNotFoundError(includes.missing(include_id), include_id) from exc
                    raise TemplateBodyError(str(exc)) from exc

        self._preloads.add(preload)
        try:
            with render_began_now():
                await preload.load(compiled.references.literal)
                await uses.read(self._render_cache.closure(compiled.references.literal))
                # The render runs in a copy of the caller's context, as ``asyncio.to_thread`` runs it.
                rendering = self._render_threads.submit(contextvars.copy_context().run, _render_on_thread)
        except BaseException:
            self._preloads.discard(preload)
            raise
        rendering.add_done_callback(lambda _ended: loop.call_soon_threadsafe(self._preloads.discard, preload))
        return await asyncio.wrap_future(rendering)

    def _forget_loads(self, matches: Callable[[str], bool]) -> None:
        """Make every evicted id read fresh: detach its read in flight and drop it from each render's preload."""
        self._loads_in_flight.detach(matches)
        for preload in list(self._preloads):
            preload.forget(matches)

    async def _check_stored(self, template_id: str, uses: StoredUses) -> None:
        """Ask ``uses`` to check the stored ``template_id``; an id it refuses as not stored is not found."""
        try:
            await uses.check_held(template_id, None)
        except HeldNameGoneError as exc:
            raise TemplateNotFoundError(str(exc)) from exc
        except FileNotFoundError as exc:
            raise TemplateNotFoundError(f"Template '{template_id}' not found.") from exc

    async def _check_source(self, resource_id: str) -> None:
        """Ask the use check of a source: as the owner of the record that holds it here, else as the reader."""
        await self._stored_uses(source_holder(resource_id)).check_held(resource_id, None)

    def _dependency_loaded(self, template_id: str, names: frozenset[str]) -> None:
        self._render_loop.includes.loaded(template_id, names)

    def _check_dependency(self, template_id: str, naming: str | None) -> None:
        """Ask the render's check of the include ``template_id`` of ``naming``, on the loop that drives the render.

        An id it refuses as not stored raises Jinja's ``TemplateNotFound``, so
        ``{% include ... ignore missing %}`` passes over it; every other refusal is marked as the
        loader's fault for :meth:`_render` and propagates as itself. Called outside a render it
        raises ``RuntimeError``.
        """
        if not getattr(self._render_loop, "active", False):
            raise RuntimeError(
                f"template dependency '{template_id}' was resolved outside a render: a dependency resolves only "
                "while render_by_id or render_templated_text drives the render"
            )
        try:
            check = self._render_loop.includes.check(template_id, naming)
            asyncio.run_coroutine_threadsafe(check, self._render_loop.loop).result()
        except FileNotFoundError as exc:
            raise TemplateNotFound(template_id) from exc
        except Exception as exc:
            self._render_loop.loader_fault = exc
            raise

    async def _load_by_id(self, template_id: str) -> str:
        """Read a template by its bare storage id, root-contained.

        Every by-id read — render/fetch/schema/``{% include %}``, not only the media
        ``load`` seam — funnels through here so the id (a storage path) is passed
        through :func:`safe_template_path` before it reaches the provider. That is the
        app-layer defense against traversal for a backend that does not self-guard: an
        id like ``../../x`` (from an untrusted backup or an LLM-driven tool) raises
        :class:`~tai42_contract.template.TemplateNotFoundError` with the guard's reason instead
        of reading outside the template root.

        A stored object that is not UTF-8 text raises
        :class:`~tai42_contract.template.TemplateNotTextError` naming ``template_id``: it exists,
        but it is not a template.

        Concurrent reads of one id share a single provider read while it is in flight.
        """
        _guarded_id(template_id)
        return await self._loads_in_flight.run(template_id, lambda: self._read_text(template_id))

    async def _read_text(self, template_id: str) -> str:
        try:
            return await self.provider.load(template_id)
        except UnicodeDecodeError as exc:
            raise TemplateNotTextError(
                f"Template '{template_id}' is not a text template: the stored object is not UTF-8 text."
            ) from exc

    def _cached_loader(self, template_id: str) -> TimedSource | None:
        """:meth:`_sync_loader`'s answer for the engine that caches what it loads, with how long it stays fresh."""
        source = self._sync_loader(template_id)
        return None if source is None else self._render_cache.dependency(source)

    def _sync_loader(self, template_id: str) -> str | None:
        """The source of the dependency ``template_id`` for the engine's loader, ``None`` when it is not stored.

        Lets {% extends %} and {% include %} fetch their dependency from async storage: called
        on the render's thread, it answers a dependency loaded before the render began from its
        source, or raises the failure its load raised, and loads any other (one named by an
        expression, or evicted since) on the loop that drives the render (:meth:`_render_scope`)
        while it waits. Called outside a render it raises ``RuntimeError``.

        A genuinely missing dependency becomes ``None`` so Jinja raises
        ``TemplateNotFound`` (keeping ``{% include ... ignore missing %}``
        working) and is remembered absent, so the next render answers ``None`` without a
        read; every other failure propagates loudly instead of being mistaken for a
        missing template, and is never remembered. A fault that is not a
        :class:`TemplateRenderError` is marked as the loader's for :meth:`_render`.
        """
        absent = self._render_cache.absent
        if template_id in absent:
            return None
        if not getattr(self._render_loop, "active", False):
            raise RuntimeError(
                f"template dependency '{template_id}' was loaded outside a render: a dependency loads only "
                "while render_by_id or render_templated_text drives the render"
            )
        try:
            source = self._render_loop.preload.answer(template_id)
            if source is not None:
                return source
            return asyncio.run_coroutine_threadsafe(self._load_by_id(template_id), self._render_loop.loop).result()
        except FileNotFoundError:
            absent.add(template_id)
            return None
        except TemplateRenderError:
            raise
        except Exception as exc:
            self._render_loop.loader_fault = exc
            raise

    async def fetch_template(self, template_id: str) -> str:
        """Return the raw (uncompiled) template text for ``template_id``.

        A missing template raises :class:`~tai42_contract.template.TemplateNotFoundError` rather
        than leaking storage's ``FileNotFoundError``; so does an id the use check refuses as not stored.
        """
        await self._check_stored(template_id, self._stored_uses())
        try:
            return await self._load_by_id(template_id)
        except FileNotFoundError as exc:
            raise TemplateNotFoundError(f"Template '{template_id}' not found.") from exc

    async def load(self, source: str, *, with_mime: bool = True) -> tuple[bytes, str | None]:
        """Resolve ``source`` to ``(bytes, mime)``.

        ``source`` is a served reference of this deployment, the path or the full link, an ``http(s)`` URL,
        a ``data:`` URI or a bare storage id. A served reference is asked for first and read in the
        process; any other source's kind is decided by its scheme, never by a fallback; any other scheme or an
        id containing ``://`` raises. A storage id is root-contained before it reaches the
        provider. ``with_mime=False`` skips the storage mime lookup and returns ``None`` for
        it. See :meth:`SourceLoader.load <tai42_skeleton.template.sources.SourceLoader.load>`.
        """
        return await self._sources.load(source, with_mime=with_mime)

    async def load_stored(self, path: str, *, with_mime: bool = True) -> tuple[bytes, str | None]:
        """Read the stored object at storage id ``path`` as ``(bytes, mime)``, root-contained.

        ``path`` is always a storage id, never a URL; ``with_mime`` is as in :meth:`load`.
        """
        return await self._sources.load_stored(path, with_mime=with_mime)

    async def load_file(self, source: str) -> str | MediaBlock:
        """Load ``source`` and decode it to extracted text OR a ``MediaBlock``.

        ``source`` is any source :meth:`load` takes. Bytes that cannot be loaded raise
        :class:`ContentNotLoadableError`; without the ``files`` extra it raises
        :class:`~tai42_skeleton.template.errors.FilesNotConfiguredError` before any read. See
        :meth:`SourceLoader.load_file <tai42_skeleton.template.sources.SourceLoader.load_file>`.
        """
        return await self._sources.load_file(source)

    async def resolve_image(self, source: str | bytes) -> ImageReference:
        """Resolve an image reference to an addressable image with its asserted ``image/*`` mime.

        A public URL or a ``data:`` URI passes through; a storage id, the path of a served reference or raw
        ``bytes`` becomes a base64 ``data:`` URI. A non-image raises. See
        :meth:`SourceLoader.resolve_image <tai42_skeleton.template.sources.SourceLoader.resolve_image>`.
        """
        return await self._sources.resolve_image(source)

    def clear_cache(self) -> None:
        """Drop every compiled template and every engine-cached dependency.

        The compiled-template clear is a no-op when that cache is off; the engine's
        dependency cache (``{% include %}``/``{% extends %}`` targets) is always
        present and is cleared whole, so no re-uploaded dependency is served stale.
        """
        self.generation += 1
        self._render_cache.clear()
        self._forget_loads(lambda _template_id: True)
        self._on_evicted(TemplateEviction(path=None))

    def evict_compiled(self, template_id: str) -> None:
        """Evict a single template from the compiled cache and the engine cache.

        The public eviction seam: a store write replaces content the compiled cache
        keys by id, so both the local write paths and a fleet ``evict_template`` op
        applied on a sibling worker drop the one stale key here. The engine-cached
        include/extends target of the same name is dropped too, so a re-uploaded
        dependency is reloaded on the next render. Idempotent — an already-absent
        key is a no-op; the compiled-cache drop is a no-op when caching is off while
        the engine-cache drop always runs.
        """
        self.generation += 1
        self._render_cache.evict(template_id)
        self._forget_loads(lambda name: name == template_id)
        self._on_evicted(TemplateEviction(path=template_id))

    def evict_dir(self, path: str) -> None:
        """Evict every compiled template under ``path/``.

        The directory counterpart of :meth:`evict_compiled`, applying the provider's
        prefix semantics (everything under ``path/``): a dir delete on this worker and
        a fleet ``evict_template`` op carrying a directory key both drop every stale
        compilation under the prefix through this one seam. Idempotent.
        """
        self.generation += 1
        prefix = path.rstrip("/") + "/"
        self._render_cache.evict_prefix(prefix)
        self._forget_loads(lambda name: name.startswith(prefix))
        self._on_evicted(TemplateEviction(path=path.rstrip("/"), prefix=True))

    def get_cache_info(self) -> CompiledCacheInfo | None:
        """The compiled-template cache's live size and bound, or ``None`` when caching is disabled."""
        return self._render_cache.info()

    async def render_by_id(
        self, template_id: str, kwargs: dict[str, Any] | None = None, locales: tuple[str, ...] = ()
    ) -> str:
        """Render the stored template ``template_id`` for the languages ``locales`` with ``kwargs`` as its context.

        Every id it tries, a variant per language and the bare one, is recorded as read before it resolves, so a later
        write of a variant that is missing now is seen by a reads recorder too. A template that
        cannot be rendered as authored raises a :class:`TemplateRenderError` whose text names
        ``template_id``; every other failure propagates as itself.
        """
        return await self._render_stored(template_id, kwargs or {}, locales, self._stored_uses())

    async def _render_stored(
        self, template_id: str, kwargs: dict[str, Any], locales: tuple[str, ...], uses: StoredUses
    ) -> str:
        """:meth:`render_by_id`, its stored ids checked by ``uses``."""
        try:
            guarded = _guarded_id(template_id)
            probes = locale_variant_ids(guarded, locales)
            for candidate in probes:
                record_template_read(candidate)
            await uses.read(self._render_cache.closure(frozenset(probes)))
            served_id, compiled = await compiled_for_locale(
                template_id, locales, lambda candidate: self._checked_compiled(candidate, uses)
            )
        except TemplateRenderError as exc:
            raise _refusal(template_id, exc, rendering=False) from exc
        try:
            context = with_locale(kwargs, locales)
            return await self._render(compiled, context, uses, served_id)
        except TemplateRenderError as exc:
            raise _refusal(template_id, exc, rendering=True) from exc

    async def _checked_compiled(self, template_id: str, uses: StoredUses) -> CompiledTemplate:
        """The compiled stored ``template_id``, once ``uses`` passes it."""
        await self._check_stored(template_id, uses)
        return await self._render_cache.compiled(template_id)

    async def _references_of(self, store_key: str) -> TemplateReferences | None:
        """The templates the one stored at ``store_key`` names; ``None`` when it holds no template.

        A key that is not stored, not text or does not parse holds no template.
        """
        try:
            return (await self._render_cache.compiled(store_key)).references
        except (TemplateNotFoundError, TemplateNotTextError, TemplateBodyError):
            return None

    def literal_includes(self, content: str) -> frozenset[str]:
        """The store keys ``content`` itself includes, extends or imports by a literal name, nothing read.

        Content that is no template (it does not parse) includes nothing.
        """
        try:
            return self._render_cache.references(content).literal
        except TemplateBodyError:
            return frozenset()

    async def roots_reaching_each(
        self, roots: frozenset[str], targets: frozenset[str], unread: frozenset[str]
    ) -> dict[str, frozenset[str]]:
        """The texts of ``roots`` that include, extend or import each of ``targets`` by a literal name, keyed by target.

        At any depth, through the texts read. Reads only the texts ``roots`` reach, never an id of
        ``unread`` and never a listing of the store.
        """
        return await roots_reaching_each(roots, targets, unread, self._references_of)

    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        """Render ``text`` — its stored resource by ``id``, else its inline ``content``.

        Rendered with its own ``kwargs`` as the render context.

        A stored id resolves through :meth:`render_by_id` (locale variants included). A text that
        cannot be rendered as authored raises a :class:`TemplateRenderError` (a missing id or
        include, a stored item that is not text, a body that does not parse or render) whose text
        names the stored id or says the text is inline; every other failure (storage, the network,
        an unconfigured manager) propagates as itself. ``locales`` also reaches an inline render,
        its first the language the ``list_format`` filter formats in.
        """
        return await self._render_text(text, locales, self._stored_uses())

    async def render_held_text(self, text: TemplatedText, holder: TextHolder) -> str:
        """Render ``text``, a text a record holds, as :meth:`render_templated_text` does with no locale.

        Its stored id, or what its inline ``content`` includes by a literal name, is used with the right
        of the principal ``holder`` answers, the record's owner.
        """
        return await self._render_text(text, (), self._stored_uses(holder))

    async def _render_text(self, text: TemplatedText, locales: tuple[str, ...], uses: StoredUses) -> str:
        if text.id is not None:
            return await self._render_stored(text.id, text.kwargs, locales, uses)

        content = text.content
        # A templated text carries exactly one source, so with no id the content is a real
        # string (present-but-empty included — an empty template renders to an empty string).
        if content is None:
            raise AssertionError
        try:
            context = with_locale(text.kwargs, locales)
            loop = asyncio.get_running_loop()
            compiled = await loop.run_in_executor(self._render_threads, self._render_cache.inline, content)
            return await self._render(compiled, context, uses, None)
        except TemplateRenderError as exc:
            raise _refusal(None, exc, rendering=False) from exc

    async def _template_source(self, content: str | None, template_id: str | None) -> str:
        """The template source a read inspects: inline ``content``, or the stored ``template_id``.

        Exactly one of the two must be given. A missing ``template_id`` raises
        :class:`~tai42_contract.template.TemplateNotFoundError`; a present-but-empty stored template is a valid (empty)
        source rather than rejected.
        """
        if content is not None and template_id is not None:
            raise ValueError("Provide either 'content' OR 'template_id', not both.")
        if content is not None:
            return content
        if template_id is None:
            raise ValueError("You must provide either a template or a template_id.")
        await self._check_stored(template_id, self._stored_uses())
        try:
            return await self._load_by_id(template_id)
        except FileNotFoundError as exc:
            raise TemplateNotFoundError(f"Template '{template_id}' not found.") from exc

    async def get_template_schema(self, content: str | None = None, template_id: str | None = None) -> dict[str, Any]:
        """Return the JSON-Schema description of a template's inputs, from ``content`` or a stored ``template_id``.

        The schema is :func:`~tai42_skeleton.template.input_schema.template_input_schema` over this
        manager's rendering environment: reading a renderable template never fails. Raises
        ``TemplateNotFoundError`` for a missing ``template_id`` and ``jinja2.TemplateError`` only when
        the template itself is broken (the app's own environment refuses to parse it) — an author
        error, not a read failure.
        """
        source = await self._template_source(content, template_id)
        return await asyncio.to_thread(template_input_schema, self._env, source)

    async def find_undeclared_variables(self, content: str | None = None, template_id: str | None = None) -> set[str]:
        """The undeclared variables in a template, from inline ``content`` or a stored ``template_id``."""
        source = await self._template_source(content, template_id)
        return await asyncio.to_thread(undeclared_variables, self._env, source)

    async def upload_template(self, path: str, content: str) -> None:
        """Store ``content`` at ``path`` and evict its compiled entry, so the next render reads it."""
        await self._store_writes.upload_template(path, content)

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        """Store raw ``data`` at ``path`` with ``content_type`` and evict its compiled entry.

        The bytes twin of :meth:`upload_template`. A text-only provider
        refuses bytes that are not UTF-8 with ``UnicodeDecodeError``, which propagates.
        """
        await self._store_writes.upload_bytes(path, data, content_type)

    async def delete_object(self, path: str, *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored object at ``path`` unless a stored object still names it.

        Every delete of a stored object goes through here, :meth:`delete_objects` or
        :meth:`delete_template_dir`, or asks no holder in :meth:`remove_objects_unasked`.
        A text that includes, extends or imports ``path`` at any depth passes its holders on to it.
        A held object raises :class:`~tai42_skeleton.template.errors.StoredObjectHeldError`
        naming its holders and deletes nothing; a holder that cannot be read raises
        :class:`~tai42_skeleton.template.errors.HolderUnreadableError`; a process no start armed to
        read the holders raises :class:`~tai42_skeleton.template.errors.StoredFileHoldUnreadableError`;
        a missing object raises ``FileNotFoundError``. ``standing`` is entered first: the held check and the provider's
        delete run inside it, so the holders are read while the stored files' records are locked.
        """
        await self._store_writes.delete_object(path, standing=standing)

    async def delete_objects(self, paths: list[str], *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored objects at ``paths`` unless a stored object still names one of them.

        The set is held-checked inside ``standing`` before any is deleted, as
        :meth:`refuse_held_objects` checks it, a refusal deleting and evicting nothing; the set is deleted in one
        provider call, an object already absent being deleted already, and each path's compiled
        entry evicted on every exit of that call.
        """
        await self._store_writes.delete_objects(paths, standing=standing)

    async def remove_objects_unasked(self, paths: list[str]) -> None:
        """Delete the stored objects at ``paths`` whoever names them, each path's compiled entry evicted.

        The undo of a create, and the removal of files with their owner's account: no holder is asked.
        """
        await self._store_writes.remove_objects_unasked(paths)

    async def refuse_held_objects(self, paths: list[str]) -> None:
        """Raise what :meth:`delete_object` raises for the first held path of ``paths``; delete nothing.

        :class:`~tai42_skeleton.template.errors.StoredObjectHeldError` naming the holders,
        :class:`~tai42_skeleton.template.errors.HolderUnreadableError` when a holder cannot be read, or
        :class:`~tai42_skeleton.template.errors.StoredFileHoldUnreadableError` in a process no start
        armed to read the holders.
        """
        await self._store_writes.refuse_held_objects(paths)

    async def delete_template(self, path: str, *, standing: AbstractAsyncContextManager[object]) -> None:
        """Delete the stored template at ``path`` and evict its compiled entry.

        The entry is evicted on every exit past the held check — the delete, the absent no-op, the
        provider's failure — before ``standing`` exits. Idempotent: an already-absent template is a
        no-op that still completes ``standing``'s body. ``standing`` is entered, and a held template
        refused inside it, as :meth:`delete_object` does.
        """
        await self._store_writes.delete_template(path, standing=standing)

    async def delete_template_dir(
        self, path: str, ids: list[str], *, standing: AbstractAsyncContextManager[object]
    ) -> None:
        """Delete the stored objects ``ids`` under ``path/`` and evict every compiled entry under it.

        A ``path`` naming the store root raises ``ValueError`` before any read. Refused with
        :class:`~tai42_skeleton.template.errors.StoredObjectHeldError`, deleting and evicting
        nothing, when a stored object names any of ``ids``, directly or through a text that reaches
        it. The set is deleted in one provider call. ``standing`` is entered first and the held
        check runs inside it, as :meth:`delete_object` runs it. Eviction runs on every exit past the
        held check, before ``standing`` exits: a failure of that call is raised as
        :class:`~tai42_skeleton.template.errors.PartialDirectoryDeleteError` with the provider's
        failure as its cause, the render state under the directory already evicted.
        """
        await self._store_writes.delete_template_dir(path, ids, standing=standing)
