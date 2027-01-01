"""Content classification + loading for :meth:`ResourceManager.load_file` and the stored-entry reader.

The type of loaded bytes is detected with Magika (a content sniff, more reliable
than an HTTP ``Content-Type`` header, which is often a generic ``octet-stream``),
then matched against a registry keyed by Magika label -> mime substring ->
extension. :func:`classify` is the one rule that decides whether bytes are text, a document
(text extracted from a non-text format) or binary, for every door this module
serves: the stored-entry reader (:func:`classify` on its sample, then
:func:`load_classified` on the whole bytes, with no second detection), which shows a
text object's stored text and a document's extracted one, and every load through
:func:`load_content` (the resources door, the ``document_link_to_text`` tool), which
extracts both. An empty object is empty text; every type Magika reports as text
loads through the strict UTF-8 decode unless an extracting handler claims it. A media handler passes
the bytes through as a :data:`~tai42_kit.media.MediaBlock`. Path-based extractors (PDF, DOCX,
XLSX, CSV, PPTX, ODT, EPUB) materialize the bytes to a temp file first.

Backing dependencies are opt-in: ``pip install 'tai42-skeleton[files]'``. Without
them, importing this module raises
:class:`~tai42_skeleton.template.errors.FilesNotConfiguredError` (code
``files-not-configured``), whose message is that install line; the operations door answers
it with the ``501``. The server starts without them: the kinds summary reports the
``files`` row ``off`` with that line, and each call that loads content refuses.
"""

from __future__ import annotations

import codecs
import mimetypes
import os
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from tai42_contract.storage import Storage
from tai42_kit.media import MediaBlock

from tai42_skeleton.template.errors import ContentNotLoadableError
from tai42_skeleton.template.files_extra import files_not_configured
from tai42_skeleton.template.settings import file_loading_settings

try:
    import ebooklib
    import pandas as pd
    from bs4 import BeautifulSoup
    from bs4.builder import HTMLTreeBuilder
    from bs4.element import CData, NavigableString, PageElement, Tag
    from ebooklib import epub
    from fastmcp.utilities.types import Audio, Image
    from langchain_community.document_loaders import Docx2txtLoader, PyPDFLoader
    from magika import Magika
    from odf import teletype
    from odf.element import Element as OdfElement
    from odf.opendocument import load as odf_load
    from odf.text import H as OdfHeading
    from odf.text import P as OdfParagraph
    from pptx import Presentation
    from pptx.shapes.autoshape import Shape
    from pptx.shapes.base import BaseShape
    from pptx.shapes.graphfrm import GraphicFrame
    from pptx.shapes.group import GroupShape
    from striprtf.striprtf import rtf_to_text
except ImportError as exc:
    raise files_not_configured() from exc

# Magika reads at most this many bytes from each end of its input (the model's
# ``block_size``), so the first and last window of an object classify it as the whole does.
DETECTION_WINDOW_BYTES = 4096


@lru_cache(maxsize=1)
def _magika_client() -> Magika:
    """Return the process-wide Magika client, built once and reused (constructing it loads a model)."""
    return Magika()


@dataclass(frozen=True)
class Detection:
    """Magika's answer for some bytes: label, mime, extension (with its dot, lowercased) and whether it is text."""

    label: str
    mime: str
    ext: str
    is_text: bool


def _identify(data: bytes, source: str | None) -> Detection:
    """Inspect ``data`` with Magika; ``source``'s own suffix is the extension hint when Magika cannot classify it."""
    output = _magika_client().identify_bytes(data).output
    label = output.label
    mime = output.mime_type

    ext = ""
    if output.extensions:
        ext = f".{output.extensions[0]}"
    elif label:
        ext = f".{label}"

    if source and (label in ("unknown", "undefined") or not ext):
        url_ext = os.path.splitext(source.split("?")[0])[1]
        if url_ext:
            ext = url_ext

    return Detection(label=label, mime=mime, ext=ext.lower(), is_text=bool(output.is_text))


def detect(data: bytes, source: str | None) -> tuple[str, str, str]:
    """Inspect ``data`` with Magika and return ``(label, mime, extension)``.

    ``extension`` includes the leading dot (e.g. ``".pdf"``) and is lowercased;
    it may be empty when neither Magika nor ``source`` yields one. When Magika
    cannot classify the content, ``source``'s own suffix is the extension hint.
    """
    detection = _identify(data, source)
    return detection.label, detection.mime, detection.ext


def detect_mime(data: bytes) -> str | None:
    """Return the Magika-detected mime for ``data`` (``None`` when unknown)."""
    return _magika_client().identify_bytes(data).output.mime_type


@contextmanager
def _temp_file(data: bytes, suffix: str) -> Iterator[str]:
    """Materialize ``data`` to a temp file with ``suffix`` for a path-based loader, removing it on exit."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        yield path
    finally:
        if os.path.exists(path):
            os.remove(path)


def _media_subtype(mime: str | None, source: str | None, kind: str) -> str:
    """Return the media subtype (``png``, ``wav``, ...) for a ``kind`` block from the detected mime.

    ``kind`` is ``image``/``audio``; falls back to a ``source``-suffix guess.
    """
    if mime and mime.startswith(f"{kind}/"):
        return mime.split("/", 1)[1]
    if source:
        guessed, _ = mimetypes.guess_type(source.split("?")[0])
        if guessed and guessed.startswith(f"{kind}/"):
            return guessed.split("/", 1)[1]
    return kind


def _load_pdf(data: bytes, _mime: str | None, _source: str | None) -> str:
    with _temp_file(data, ".pdf") as path:
        return "\n".join(doc.page_content for doc in PyPDFLoader(path).load())


def _load_docx(data: bytes, _mime: str | None, _source: str | None) -> str:
    with _temp_file(data, ".docx") as path:
        return "\n".join(doc.page_content for doc in Docx2txtLoader(path).load())


def _markdown_table(rows: Sequence[Sequence[str]]) -> str:
    """``rows``, the header first, as a markdown table of their own texts: no cell is read as a number."""
    header, *body = rows
    return pd.DataFrame(body, columns=list(header)).to_markdown(index=False, disable_numparse=True)


def _cell_text(value: object) -> str:
    """The text of a workbook's typed cell: a whole number without the ``.0`` of its float."""
    if value is None:
        return ""
    return str(value).removesuffix(".0") if isinstance(value, float) else str(value)


def _sheet_rows(rows: Iterable[Sequence[object]]) -> list[list[str]]:
    """A sheet's rows of one width, without the blank rows and columns after its last value."""
    texts = [[_cell_text(value) for value in row] for row in rows]
    while texts and not any(texts[-1]):
        texts.pop()
    width = max((index for row in texts for index, text in enumerate(row, start=1) if text), default=0)
    return [[*row[:width], *[""] * (width - len(row))] for row in texts]


def _load_xlsx(data: bytes, _mime: str | None, _source: str | None) -> str:
    sections: list[str] = []
    with _temp_file(data, ".xlsx") as path, pd.ExcelFile(path, engine="openpyxl") as workbook:
        for sheet in workbook.book.worksheets:
            sheet.reset_dimensions()  # a file may state fewer cells than it holds
            sections.append(f"## {sheet.title}")
            rows = _sheet_rows(sheet.iter_rows(values_only=True))
            if rows:
                sections.append(_markdown_table(rows))
    return "\n\n".join(sections)


def _csv_rows(path: str, width: int) -> pd.DataFrame:
    """The rows of the CSV at ``path``, header included, as texts of ``width`` columns; a longer row raises."""
    return pd.read_csv(path, header=None, names=range(width), index_col=False, dtype=str, na_filter=False)


def _load_csv(data: bytes, _mime: str | None, _source: str | None) -> str:
    with _temp_file(data, ".csv") as path:
        width = pd.read_csv(path, header=None, index_col=False, dtype=str, na_filter=False, nrows=1).shape[1]
        try:
            rows = _csv_rows(path, width)
        except pd.errors.ParserError as ragged:
            # A row may end in one empty field past the header's; a value there is a ragged row.
            try:
                wider = _csv_rows(path, width + 1)
            except pd.errors.ParserError:
                raise ragged from None
            if any(wider[width]):
                raise
            rows = wider.drop(columns=width)
        return _markdown_table(rows.to_numpy().tolist())


def _shape_texts(shapes: Iterable[BaseShape]) -> Iterator[str]:
    """The text of each of ``shapes`` that holds one, in order: a text frame's, a table's, a group's shapes'."""
    for shape in shapes:
        if isinstance(shape, GroupShape):
            yield from _shape_texts(shape.shapes)
        elif isinstance(shape, GraphicFrame) and shape.has_table:
            table = shape.table
            yield _markdown_table([[cell.text for cell in row.cells] for row in table.rows])
        elif isinstance(shape, Shape):
            yield shape.text_frame.text


def _load_pptx(data: bytes, _mime: str | None, _source: str | None) -> str:
    with _temp_file(data, ".pptx") as path:
        return "\n".join(text for slide in Presentation(path).slides for text in _shape_texts(slide.shapes))


def _odf_text_blocks(root: OdfElement) -> Iterator[OdfElement]:
    """Every heading and paragraph under ``root``, in document order."""
    kinds = {kind(check_grammar=False).qname for kind in (OdfHeading, OdfParagraph)}
    pending = [root]
    while pending:
        element = pending.pop()
        if element.nodeType != element.ELEMENT_NODE:
            continue
        if element.qname in kinds:
            yield element
        pending.extend(reversed(element.childNodes))


def _load_odt(data: bytes, _mime: str | None, _source: str | None) -> str:
    with _temp_file(data, ".odt") as path:
        return "\n".join(teletype.extractText(block) for block in _odf_text_blocks(odf_load(path).topnode))


_CELL_TAGS = frozenset({"td", "th"})
_BLOCK_TAGS = HTMLTreeBuilder.DEFAULT_BLOCK_ELEMENTS.union(
    ("html", "head", "title", "body", "br", "center", "hgroup", "menu", "dir", "search", "dialog"),
    ("details", "summary", "legend", "select", "optgroup", "option", "caption", "thead", "tbody", "tr"),
)


def _markup_text(markup: bytes) -> str:
    """The text of an HTML document, that of neighbouring blocks apart.

    Where the document itself leaves no white space between them, a tab parts two cells of a row and a line feed any
    other two blocks; inline markup parts nothing.
    """
    parts: list[str] = []
    gap = ""
    pending: list[PageElement | str] = [BeautifulSoup(markup, "html.parser")]
    while pending:
        node = pending.pop()
        if isinstance(node, Tag):
            edge = "\t" if node.name in _CELL_TAGS else "\n" if node.name in _BLOCK_TAGS else ""
            pending.extend((edge, *reversed(node.contents), edge))
        elif type(node) is str:
            gap = "\n" if "\n" in (gap, node) else gap or node
        elif type(node) in (NavigableString, CData) and node:  # a comment, a script or a style is another type
            text = str(node)
            if gap and parts and not (parts[-1][-1].isspace() or text[0].isspace()):
                parts.append(gap)
            parts.append(text)
            gap = ""
    return "".join(parts)


def _load_epub(data: bytes, _mime: str | None, _source: str | None) -> str:
    with _temp_file(data, ".epub") as path:
        book = epub.read_epub(path)
        return "\n".join(_markup_text(item.get_content()) for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT))


def _load_html(data: bytes, _mime: str | None, _source: str | None) -> str:
    return _markup_text(data)


def _decode_utf8(data: bytes, source: str | None) -> str:
    """Strictly decode text bytes: non-UTF-8 bytes raise loudly rather than silently corrupt."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContentNotLoadableError(f"{source!r} is detected as text but is not UTF-8: {exc}") from exc


def _load_rtf(data: bytes, _mime: str | None, source: str | None) -> str:
    return rtf_to_text(_decode_utf8(data, source))


def _load_text(data: bytes, _mime: str | None, source: str | None) -> str:
    return _decode_utf8(data, source)


def _load_image(data: bytes, mime: str | None, source: str | None) -> MediaBlock:
    return Image(data=data, format=_media_subtype(mime, source, "image"))


def _load_audio(data: bytes, mime: str | None, source: str | None) -> MediaBlock:
    return Audio(data=data, format=_media_subtype(mime, source, "audio"))


@dataclass(frozen=True)
class Handler:
    """One registry entry: the labels, mime substrings and extensions it matches, its loader and its kind.

    The loader turns the bytes into text or a ``MediaBlock``. ``kind`` is ``"text"`` for the
    plain-text decode, ``"extracted"`` for a handler that parses a format into text, and
    ``"media"`` for a pass-through of image or audio bytes.
    """

    labels: tuple[str, ...]
    mime_substrings: tuple[str, ...]
    extensions: tuple[str, ...]
    load: Callable[[bytes, str | None, str | None], str | MediaBlock]
    kind: Literal["text", "extracted", "media"]


# No mime with "xml" in it is named here: Magika gives office archives such a mime, and reports as text what is XML.
_TEXT_HANDLER = Handler(
    ("txt", "markdown", "json", "xml", "yaml"),
    ("text/", "json", "yaml"),
    (".txt", ".md", ".json", ".xml", ".yaml", ".yml"),
    _load_text,
    "text",
)

# Order matters for the mime/extension fallback passes: an earlier entry wins. XLSX matches no mime: Magika gives the
# binary workbook (XLSB), which no reader here reads, the same one.
_REGISTRY: tuple[Handler, ...] = (
    Handler(("pdf",), ("pdf",), (".pdf",), _load_pdf, "extracted"),
    Handler(("docx",), ("wordprocessingml.document",), (".docx",), _load_docx, "extracted"),
    Handler(("xlsx",), (), (".xlsx",), _load_xlsx, "extracted"),
    Handler(("csv",), ("csv",), (".csv",), _load_csv, "extracted"),
    Handler(("pptx",), ("presentationml.presentation",), (".pptx",), _load_pptx, "extracted"),
    Handler(("odt",), ("opendocument.text",), (".odt",), _load_odt, "extracted"),
    Handler(("epub",), ("epub",), (".epub",), _load_epub, "extracted"),
    Handler(("html", "xhtml"), ("html",), (".html", ".htm"), _load_html, "extracted"),
    Handler(("rtf",), ("rtf",), (".rtf",), _load_rtf, "extracted"),
    _TEXT_HANDLER,
    Handler(
        ("png", "jpeg", "gif", "webp"),
        ("image/",),
        (".png", ".jpg", ".jpeg", ".gif", ".webp"),
        _load_image,
        "media",
    ),
    Handler(("mp3", "wav"), ("audio/",), (".mp3", ".wav"), _load_audio, "media"),
)


def _find_handler(label: str, mime: str | None, ext: str) -> Handler | None:
    """Resolve a handler by Magika label, then mime substring, then extension; ``None`` when none matches."""
    for handler in _REGISTRY:
        if label in handler.labels:
            return handler
    for handler in _REGISTRY:
        if mime and any(fragment in mime for fragment in handler.mime_substrings):
            return handler
    for handler in _REGISTRY:
        if ext and ext in handler.extensions:
            return handler
    return None


@dataclass(frozen=True)
class Classified:
    """The handler bytes load through (``None``: unsupported), the detection behind it, and the entry kind."""

    handler: Handler | None
    detection: Detection
    kind: Literal["text", "document", "binary"]


# Magika's own answer for empty bytes, given without loading the model.
_EMPTY_DETECTION = Detection(label="empty", mime="inode/x-empty", ext="", is_text=False)


def classify(data: bytes, source: str | None) -> Classified:
    """The one text, document or binary rule for every door this module serves.

    ``data`` is an object's whole bytes, or its first and last
    :data:`DETECTION_WINDOW_BYTES`: Magika reads only those two windows, so both classify
    the object alike and the result loads its whole bytes through :func:`load_classified`.
    Empty bytes are empty text, with no detection. Otherwise a text or extracting
    handler matched by the detection wins; failing that, bytes Magika reports as text,
    and bytes no handler matches that read as UTF-8 text (:func:`_reads_as_utf8_text`;
    Magika names no type for some short text), load through the strict UTF-8 decode;
    otherwise the media handler matched, or none.
    An extracting handler gives ``"document"`` when the stored bytes are not text
    (PDF, DOCX, XLSX, …) and ``"text"`` when they are (CSV, HTML, RTF).
    """
    if not data:
        return Classified(handler=_TEXT_HANDLER, detection=_EMPTY_DETECTION, kind="text")
    detection = _identify(data, source)
    handler = _find_handler(detection.label, detection.mime, detection.ext)
    if handler is not None and handler.kind == "extracted":
        return Classified(handler=handler, detection=detection, kind="text" if detection.is_text else "document")
    if handler is not None and handler.kind == "text":
        return Classified(handler=handler, detection=detection, kind="text")
    if detection.is_text or (handler is None and _reads_as_utf8_text(data)):
        return Classified(handler=_TEXT_HANDLER, detection=detection, kind="text")
    return Classified(handler=handler, detection=detection, kind="binary")


def _decodes_as_utf8(data: bytes, *, final: bool) -> bool:
    """Whether ``data`` decodes as UTF-8; with ``final`` false, a character cut at its end is allowed."""
    try:
        codecs.getincrementaldecoder("utf-8")().decode(data, final=final)
    except UnicodeDecodeError:
        return False
    return True


def _reads_as_utf8_text(data: bytes) -> bool:
    """Whether ``data`` reads as UTF-8 text: it holds no NUL byte and decodes as UTF-8.

    Bytes of exactly two :data:`DETECTION_WINDOW_BYTES` may be an object's first and last
    window joined, where each window's edge can cut a character: the first window may end
    inside one and the last may start inside one. The whole bytes still load through the
    strict decode.
    """
    if b"\x00" in data:
        return False
    window = DETECTION_WINDOW_BYTES
    if len(data) != 2 * window:
        return _decodes_as_utf8(data, final=True)
    head, tail = data[:window], data[window:]
    cut = 0
    while cut < 3 and cut < len(tail) and 0x80 <= tail[cut] <= 0xBF:
        cut += 1
    return _decodes_as_utf8(head, final=False) and _decodes_as_utf8(tail[cut:], final=True)


def check_within_cap(size: int) -> None:
    """Refuse content of ``size`` bytes over ``FILE_LOADING_MAX_BYTES``, before any detection or parse."""
    cap = file_loading_settings().max_bytes
    if size > cap:
        raise ContentNotLoadableError(f"document is {size} bytes, over the {cap}-byte FILE_LOADING_MAX_BYTES cap")


def over_cap_error(cap: int) -> ContentNotLoadableError:
    """The refusal of content a read bounded by ``cap``, ``FILE_LOADING_MAX_BYTES``, found over it."""
    return ContentNotLoadableError(f"document is over the {cap}-byte FILE_LOADING_MAX_BYTES cap")


async def read_within_cap(provider: Storage, path: str) -> bytes:
    """Read the object at ``path`` whole, refusing it once it is over ``FILE_LOADING_MAX_BYTES``.

    The read asks for one byte past the cap, so the bound holds on the bytes actually
    read: an object over the cap is refused without being read whole, whatever size a
    stat reported for it before. ``FileNotFoundError`` propagates.
    """
    cap = file_loading_settings().max_bytes
    data = await provider.load_range(path, 0, cap + 1)
    if len(data) > cap:
        raise over_cap_error(cap)
    return data


def load_content(data: bytes, source: str | None) -> str | MediaBlock:
    """Classify ``data`` and load it into text or a ``MediaBlock``.

    ``source`` (the originating url/path, when known) supplies the suffix fallback
    for content Magika cannot classify. Raises :class:`ContentNotLoadableError` for
    bytes over the ``FILE_LOADING_MAX_BYTES`` cap (checked BEFORE any detection or
    parse, whatever read produced the bytes), an unsupported
    type, text bytes that are not UTF-8, and an extracting handler's failure on the
    bytes (an encrypted or truncated PDF, a ragged CSV); the parser's error is the
    cause. A host fault during extraction (``OSError``, ``MemoryError``) propagates.
    """
    check_within_cap(len(data))
    return _load(data, classify(data, source), source)


def load_classified(data: bytes, classified: Classified, source: str | None) -> str | MediaBlock:
    """What a stored entry shows of ``data``, by ``classified``, the decision :func:`classify` made on its sample.

    A text object's content is its stored text, markup and all; any other is loaded as :func:`load_content` loads it.
    Raises as :func:`load_content` does; the cap is checked before the handler runs.
    """
    check_within_cap(len(data))
    if classified.kind == "text":
        return _decode_utf8(data, source)
    return _load(data, classified, source)


def _load(data: bytes, classified: Classified, source: str | None) -> str | MediaBlock:
    """Run the classified handler on ``data``; an extracting handler's own failure is a ``ContentNotLoadableError``."""
    handler = classified.handler
    detection = classified.detection
    if handler is None:
        raise ContentNotLoadableError(
            f"Unsupported file type: label={detection.label!r} mime={detection.mime!r} extension={detection.ext!r}"
        )
    mime = detection.mime
    if handler.kind != "extracted":
        return handler.load(data, mime, source)
    try:
        return handler.load(data, mime, source)
    except (ContentNotLoadableError, OSError, MemoryError):
        raise
    except Exception as exc:
        detail = str(exc).strip()
        raise ContentNotLoadableError(
            f"{source!r} could not be extracted as {handler.labels[0]}: {type(exc).__name__}"
            + (f": {detail}" if detail else "")
        ) from exc


__all__ = [
    "DETECTION_WINDOW_BYTES",
    "Classified",
    "Detection",
    "Handler",
    "check_within_cap",
    "classify",
    "detect",
    "detect_mime",
    "load_classified",
    "load_content",
    "over_cap_error",
    "read_within_cap",
]
