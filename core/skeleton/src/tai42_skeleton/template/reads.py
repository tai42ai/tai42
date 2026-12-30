"""Record which stored templates the renders inside a block resolve or probe.

A block pushes a fresh set onto a context-local tuple; every recording point adds the id to
every set on the tuple, so nested blocks each see their own reads. A render runs on a worker
thread through ``asyncio.to_thread``, which copies the context: the copied tuple holds the same
set objects, so the thread's records land in the caller's sets. :class:`RecordingEnvironment` is the
sandboxed Jinja environment whose template lookups record the names they resolve.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, cast

from jinja2 import Environment, FunctionLoader
from jinja2 import Template as JinjaTemplate
from jinja2.environment import TemplateModule
from jinja2.runtime import Context
from jinja2.sandbox import SandboxedEnvironment

_READS: ContextVar[tuple[set[str], ...]] = ContextVar("tai42_template_reads", default=())
# The included text whose names the engine is resolving; ``None``: the text rendered.
_NAMING: ContextVar[str | None] = ContextVar("tai42_naming_text", default=None)


@contextmanager
def template_reads() -> Iterator[set[str]]:
    """Yield the set every render inside the block records its template ids into."""
    reads: set[str] = set()
    token = _READS.set((*_READS.get(), reads))
    try:
        yield reads
    finally:
        _READS.reset(token)


@contextmanager
def unrecorded_reads() -> Iterator[None]:
    """A block whose renders no enclosing :func:`template_reads` block records; a block opened inside still does."""
    token = _READS.set(())
    try:
        yield
    finally:
        _READS.reset(token)


def record_template_read(template_id: str) -> None:
    """Add ``template_id`` to the set of every enclosing :func:`template_reads` block."""
    for reads in _READS.get():
        reads.add(template_id)


@contextmanager
def _named_by(parent: str | None) -> Iterator[None]:
    """A block that resolves the names the text ``parent`` includes."""
    token = _NAMING.set(parent)
    try:
        yield
    finally:
        _NAMING.reset(token)


class StoredText(JinjaTemplate):
    """A compiled text; one the loader loaded carries the store keys it includes, extends or imports by a literal."""

    names: frozenset[str] = frozenset()

    def _get_default_module(self, ctx: Context | None = None) -> TemplateModule:
        """The text as the module an import binds, made at every import.

        The engine keeps one module per compiled text; it holds what the text included for one
        reader, and would serve it unchecked and unrefreshed to the next.
        """
        passed = {} if ctx is None else {key: ctx.parent[key] for key in ctx.globals_keys - self.globals.keys()}
        return self.make_module(passed)


class StoredTextLoader(FunctionLoader):
    """The loader of included texts: each compiled with the names ``names_of`` reads in its source."""

    def __init__(self, load: Callable[[str], Any], names_of: Callable[[Environment, str], frozenset[str]]) -> None:
        """Load each text through ``load``, as :class:`jinja2.FunctionLoader` does."""
        super().__init__(load)
        self._names_of = names_of

    def load(self, environment: Environment, name: str, globals: Any = None) -> StoredText:  # noqa: A002 - jinja's own parameter name
        """Compile the text ``name`` and note the names it holds."""
        source, filename, uptodate = self.get_source(environment, name)
        code = environment.compile(source, name, filename)
        text = cast(StoredText, StoredText.from_code(environment, code, globals or {}, uptodate))
        text.names = self._names_of(environment, source)
        return text


class RecordingEnvironment(SandboxedEnvironment):
    """The sandboxed environment that records every template name a render resolves, and checks each it loads.

    ``{% include %}``, ``{% extends %}`` and ``{% import %}`` reach their targets through
    these two public methods (``get_or_select_template`` delegates to them), so each target
    — a cache hit or a load, found or missing — is recorded before it resolves. Each name either
    method tries is then passed to ``check_load``, with the name of the text that includes it
    (``None``: the text rendered), before the engine's cache or its loader answers it; ``check_load``
    raises ``TemplateNotFound`` for a name the render may not load. Each text found is passed to
    ``on_loaded`` with the names it includes by a literal.
    """

    template_class = StoredText

    def __init__(
        self,
        *,
        loader: StoredTextLoader,
        check_load: Callable[[str, str | None], None],
        on_loaded: Callable[[str, frozenset[str]], None],
    ) -> None:
        """Build the environment, asking ``check_load`` of every name a render tries."""
        super().__init__(loader=loader)
        self._check_load = check_load
        self._on_loaded = on_loaded

    def _load_template(self, name: str, globals: Any) -> JinjaTemplate:  # noqa: A002 - jinja's own parameter name
        """Ask ``check_load`` of ``name``, then resolve it from the engine's cache or its loader."""
        self._check_load(name, _NAMING.get())
        template = cast(StoredText, super()._load_template(name, globals))
        self._on_loaded(name, template.names)
        return template

    def get_template(self, name: Any, parent: str | None = None, globals: Any = None) -> JinjaTemplate:  # noqa: A002 - jinja's own parameter name
        """Record ``name`` (a template name, not an already-loaded template), then resolve it."""
        if isinstance(name, str):
            record_template_read(name)
        with _named_by(parent):
            return super().get_template(name, parent, globals)

    def select_template(self, names: Any, parent: str | None = None, globals: Any = None) -> JinjaTemplate:  # noqa: A002 - jinja's own parameter name
        """Record every name in ``names``, then resolve the first that exists."""
        if not isinstance(names, str):
            for candidate in names:
                if isinstance(candidate, str):
                    record_template_read(candidate)
        with _named_by(parent):
            return super().select_template(names, parent, globals)
