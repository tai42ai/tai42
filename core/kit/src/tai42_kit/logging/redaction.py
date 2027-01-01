"""Process-wide log redaction: two registries features fill, and URL credential masking.

A feature that can leak a secret into a log line registers a redactor — a set of
substring ``markers`` and a ``redact`` function — and never installs a logging hook
of its own:

* :func:`register_record_redactor` feeds the record factory that
  :func:`install_record_redaction` chains over ``logging.getLogRecordFactory()``.
  The record is scrubbed at creation, before any handler sees it, so every sink —
  late handlers, ``propagate=False`` loggers, ``logging.lastResort`` — emits the
  redacted text.
* :func:`register_transport_redaction` feeds one filter on each of the
  :data:`TRANSPORT_LOGGERS`, which render outbound request URLs. A logger filter
  runs in ``Logger.handle`` before any handler, own or propagated.

Both apply the same rules to a record: it is rendered once (``getMessage``), and when a
redactor's marker occurs in that text or in ``str(args)``, the text is passed through
every matching redactor and the ``args`` cleared so no formatter re-interpolates the
source. A record of the access logger keeps its ``args``, each text one redacted by
itself: its formatter builds the line from them. ``stack_info`` is redacted when a marker
occurs in it, and an exception whose text holds one is replaced by a
:class:`RedactedError` that carries the redacted text, so a handler that formats the
exception itself prints that. A marker-free record keeps its fields as they are. A
redaction that raises fails the record closed: its renderable fields are replaced
by :data:`REDACTOR_FAILED`, because a hook exception would otherwise propagate into
the caller's ``log`` call and an unmasked secret must never pass.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Final, Literal, NamedTuple

URL_REDACTION: Final = "***"
REDACTOR_FAILED: Final = "[log redactor error: record suppressed]"
#: The access logger; its formatter rebuilds the request line from the record's ``args``.
ACCESS_LOGGER_NAME: Final = "uvicorn.access"
#: Every logger httpx, httpx2 and the connection libraries under them log on. A parent logger's
#: filter is never asked about a child's record, so each child is named.
TRANSPORT_LOGGERS: Final = (
    "httpx",
    "httpx2",
    *(
        f"{library}{child}"
        for library in ("httpcore", "httpcore2")
        for child in ("", ".connection", ".http11", ".http2", ".proxy", ".socks")
    ),
)

RecordScope = Literal["tai", "process"]

_VALID_SCOPES: Final = ("tai", "process")


class RedactedError(Exception):
    """Stands on a log record for an exception whose text held a secret; its own text is that one, redacted."""


class _Redactor(NamedTuple):
    markers: tuple[str, ...]
    redact: Callable[[str], str]


class _Registry:
    """Redactors by name; registering a name again replaces its entry.

    ``active`` is an immutable snapshot rebuilt on registration, so the per-record
    hooks read it without copying or locking.
    """

    def __init__(self) -> None:
        self._by_name: dict[str, _Redactor] = {}
        self.active: tuple[_Redactor, ...] = ()

    def register(self, name: str, redactor: _Redactor) -> None:
        self._by_name[name] = redactor
        self.active = tuple(self._by_name.values())

    def registrations(self) -> dict[str, _Redactor]:
        return dict(self._by_name)

    def restore(self, before: Mapping[str, _Redactor]) -> None:
        self._by_name = dict(before)
        self.active = tuple(self._by_name.values())


_RECORD_REDACTORS = _Registry()
_TRANSPORT_REDACTORS = _Registry()

# Which records the installed factory scrubs. Only ever widens to "process"; the live
# wrapper reads it per record, so a widening takes effect on an installed wrapper.
_SCOPE: RecordScope = "tai"

# Marks the wrapping factory so a repeat install chains nothing.
_FACTORY_TAG: Final = "_tai42_record_redaction"

# The "tai" scope: the tai package family's module loggers (``tai42_*`` and dotted
# children), a logger named after the product (``tai`` / ``tai.*``), and the MCP
# client/server library trees the runtime drives, whose session layers log request
# content.
_TAI_SCOPE_EXACT: Final = ("tai", "mcp", "fastmcp")
_TAI_SCOPE_PREFIXES: Final = ("tai42_", "tai42.", "tai.", "mcp.", "fastmcp.")

# Renders an ``exc_info`` tuple to the text a default handler would emit.
_EXC_FORMATTER = logging.Formatter()


def _validated(kind: str, name: str, markers: tuple[str, ...], redact: Callable[[str], str]) -> _Redactor:
    if not markers:
        raise ValueError(f"{kind} redactor {name!r}: at least one marker is required")
    for marker in markers:
        if not isinstance(marker, str) or not marker:
            raise ValueError(f"{kind} redactor {name!r}: every marker must be a non-empty string, got {marker!r}")
    return _Redactor(markers=tuple(markers), redact=redact)


def _matching(redactors: Iterable[_Redactor], *texts: str) -> list[_Redactor]:
    return [r for r in redactors if any(marker in text for text in texts for marker in r.markers)]


def _apply(redactors: list[_Redactor], text: str) -> str:
    for redactor in redactors:
        text = redactor.redact(text)
    return text


def _redact_record(record: logging.LogRecord, redactors: tuple[_Redactor, ...]) -> None:
    """Scrub ``record`` in place with every redactor whose marker it carries."""
    printed = record.getMessage()
    # A sink may print an argument the text leaves out; the repr alone would not do, since it escapes quotes.
    args_text = str(record.args) if record.args else ""
    hits = _matching(redactors, printed, args_text)
    if hits and record.name == ACCESS_LOGGER_NAME and isinstance(record.args, tuple):
        record.args = tuple(_apply(hits, arg) if isinstance(arg, str) else arg for arg in record.args)
    elif hits:
        record.msg = _apply(hits, printed)
        record.args = None

    # ``Formatter.format`` reuses a non-empty ``exc_text`` verbatim, so an exception is
    # rendered here only to be scanned, and kept rendered only when it is redacted.
    if record.exc_info or record.exc_text:
        exc_text = record.exc_text or _EXC_FORMATTER.formatException(record.exc_info)  # type: ignore[arg-type]
        hits = _matching(redactors, exc_text)
        if hits:
            record.exc_text = _apply(hits, exc_text)
            record.exc_info = (RedactedError, RedactedError(record.exc_text), None)

    if record.stack_info:
        hits = _matching(redactors, record.stack_info)
        if hits:
            record.stack_info = _apply(hits, record.stack_info)


def _fail_closed(record: logging.LogRecord) -> None:
    record.msg = REDACTOR_FAILED
    record.args = None
    record.exc_info = None
    record.exc_text = None
    record.stack_info = None


def _redact_or_fail_closed(record: logging.LogRecord, redactors: tuple[_Redactor, ...]) -> None:
    try:
        _redact_record(record, redactors)
    except Exception:
        # Re-logging here would re-enter the hook, so the failure is carried by the
        # record itself: its text becomes REDACTOR_FAILED.
        _fail_closed(record)


def _is_tai_logger(name: str) -> bool:
    return name in _TAI_SCOPE_EXACT or name.startswith(_TAI_SCOPE_PREFIXES)


def register_record_redactor(name: str, *, markers: tuple[str, ...], redact: Callable[[str], str]) -> None:
    """Register (or replace, by ``name``) a redactor the record factory applies to in-scope records.

    Registration alone installs nothing; :func:`install_record_redaction` chains the
    factory. Raises ``ValueError`` when ``markers`` is empty or holds anything but a
    non-empty string.
    """
    _RECORD_REDACTORS.register(name, _validated("record", name, markers, redact))


def install_record_redaction(scope: RecordScope = "tai") -> None:
    """Chain one redacting wrapper over ``logging.getLogRecordFactory()``.

    ``"tai"`` scrubs the tai logger family (``tai``, ``mcp``, ``fastmcp`` and names
    starting ``tai42_``, ``tai42.``, ``tai.``, ``mcp.``, ``fastmcp.``), so an embedding
    host's own records pass untouched; ``"process"`` scrubs every record. The scope
    only widens: a later ``"tai"`` install never narrows ``"process"``. Idempotent:
    the wrapper is tagged and a repeat install chains nothing.
    """
    global _SCOPE

    if scope not in _VALID_SCOPES:
        raise ValueError(f"scope must be one of {', '.join(map(repr, _VALID_SCOPES))}; got {scope!r}.")
    if scope == "process":
        _SCOPE = "process"

    previous_factory = logging.getLogRecordFactory()
    if getattr(previous_factory, _FACTORY_TAG, False):
        return

    def redacting_factory(*args: object, **kwargs: object) -> logging.LogRecord:
        record = previous_factory(*args, **kwargs)  # type: ignore[arg-type]
        redactors = _RECORD_REDACTORS.active
        if not redactors or (_SCOPE != "process" and not _is_tai_logger(record.name)):
            return record
        _redact_or_fail_closed(record, redactors)
        return record

    setattr(redacting_factory, _FACTORY_TAG, True)
    logging.setLogRecordFactory(redacting_factory)


class _TransportRedactionFilter(logging.Filter):
    """Applies every registered transport redactor; redacts, never drops."""

    def filter(self, record: logging.LogRecord) -> bool:
        redactors = _TRANSPORT_REDACTORS.active
        if redactors:
            _redact_or_fail_closed(record, redactors)
        return True


def register_transport_redaction(name: str, *, markers: tuple[str, ...], redact: Callable[[str], str]) -> None:
    """Register (or replace, by ``name``) a redactor for the :data:`TRANSPORT_LOGGERS` records.

    Installs, once, one filter on each transport logger that applies every
    registered transport redactor. Raises ``ValueError`` when ``markers`` is empty or
    holds anything but a non-empty string.
    """
    _TRANSPORT_REDACTORS.register(name, _validated("transport", name, markers, redact))
    for logger_name in TRANSPORT_LOGGERS:
        target = logging.getLogger(logger_name)
        if not any(isinstance(existing, _TransportRedactionFilter) for existing in target.filters):
            target.addFilter(_TransportRedactionFilter())


class RedactionRegistrations:
    """An opaque token for the redactors registered at one moment.

    Made by :func:`redaction_registrations` and read only by :func:`restore_redaction_registrations`.
    """

    __slots__ = ("_record", "_transport")

    _record: Mapping[str, _Redactor]
    _transport: Mapping[str, _Redactor]

    @classmethod
    def _taken(cls) -> RedactionRegistrations:
        """A token holding the redactors as they stand now."""
        token = cls.__new__(cls)
        token._record = _RECORD_REDACTORS.registrations()
        token._transport = _TRANSPORT_REDACTORS.registrations()
        return token


def redaction_registrations() -> RedactionRegistrations:
    """The record and transport redactors registered now, for :func:`restore_redaction_registrations` to put back."""
    return RedactionRegistrations._taken()


def restore_redaction_registrations(registrations: RedactionRegistrations) -> None:
    """Make the record and transport redactors those ``registrations`` holds; one first registered since is dropped.

    What is installed on the record factory and the transport loggers stays, and so does the record scope.
    """
    _RECORD_REDACTORS.restore(registrations._record)
    _TRANSPORT_REDACTORS.restore(registrations._transport)


# A URL in free text, or several joined by a separator. An apostrophe belongs to it, since a
# password may hold one, except at its end, where it closes a quoted URL. The scheme quantifier
# is bounded so a long run of scheme-valid characters not followed by ``://`` scans linearly
# instead of backtracking quadratically.
_URL_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.\-]{0,62}://[^\s\"<>]*[^\s\"<>']")

# The userinfo of an address: from its ``//``, or from the start of one written without a
# scheme, to the last ``@`` before the first ``/``, ``?`` or ``#``.
_USERINFO_RE = re.compile(r"(\A(?://)?|://)[^/?#]*@")

# An address up to the end of its host, an IPv6 one in its brackets.
_TO_HOST_END_RE = re.compile(r"(\A(?://)?|://)(?:[^/?#]*@)?(\[[^\]/?#]*\]|[^:/?#]*)")

# The separator and the scheme of a further address joined to an authority.
_JOINED_SCHEME = r"[^\w.+/?#][a-zA-Z][a-zA-Z0-9+.\-]{0,62}"
_JOINED_SCHEME_RE = re.compile(rf"{_JOINED_SCHEME}\Z")

# The port after a host's colon, up to the end of the authority or to a further address joined
# to it. The digits are bounded, so one too long for a port is none.
_PORT_RE = re.compile(rf":0*([0-9]{{1,5}})(?=[/?#]|{_JOINED_SCHEME}://)")
_HIGHEST_PORT = 65535

# A query, up to the fragment that ends it.
_QUERY_RE = re.compile(r"\?[^#]*")


def redact_url_userinfo(url: str) -> str:
    """``scheme://user:pass@host/…`` -> ``scheme://***@host/…``.

    The authority ends at the first ``/``, ``?`` or ``#``; the userinfo runs to its
    last ``@``, so an ``@`` inside a password cannot leak. An address without a scheme
    (``user:pass@host:port``) and every further address inside this one are masked the
    same way.

    Where an ``@`` follows an authority whose host's colon has no port after it, the
    authority ended inside a password that holds an unescaped ``/``, ``?`` or ``#``:
    everything up to the last ``@`` of ``url`` is masked, the host too where there was no
    password (``http://host:/a@b``). A password whose start reads as a port
    (``user:12#rest@host``), or that starts with ``//`` where the text before its colon reads
    as a scheme (``user://rest@host`` at the start of ``url``, ``my-user://rest@host``), makes
    an address like any good one and is not masked as such a password.
    Any other string with no ``@`` in an authority is returned unchanged.
    """
    return _USERINFO_RE.sub(rf"\1{URL_REDACTION}@", _mask_split_password(url))


def _mask_split_password(url: str) -> str:
    last_at = url.rfind("@")
    for address in _TO_HOST_END_RE.finditer(url):
        host_end = address.end()
        if host_end >= last_at or url[host_end] != ":" or _ends_scheme(address):
            continue
        if not _has_port(url, host_end):
            return f"{url[: address.end(1)]}{URL_REDACTION}{url[last_at:]}"
    return url


def _ends_scheme(address: re.Match[str]) -> bool:
    """Whether the colon after ``address``'s host is that of a scheme's ``://``."""
    if not address.string.startswith("://", address.end()):
        return False
    return address.start(2) == 0 or _JOINED_SCHEME_RE.search(address[2]) is not None


def _has_port(url: str, colon: int) -> bool:
    port = _PORT_RE.match(url, colon)
    return port is not None and int(port[1]) <= _HIGHEST_PORT


def _redact_query_match(match: re.Match[str]) -> str:
    pairs = []
    for pair in match.group(0).split("&"):
        key, eq, _value = pair.partition("=")
        pairs.append(f"{key}{eq}{URL_REDACTION}" if eq else pair)
    return "&".join(pairs)


def _redact_url_match(match: re.Match[str]) -> str:
    return _QUERY_RE.sub(_redact_query_match, redact_url_userinfo(match.group(0)))


def redact_urls_in_text(text: str) -> str:
    """Mask every URL in free text: its userinfo and every query-string value become ``***``.

    URLs joined by a separator other than a space are masked one by one.
    Non-URL text is left untouched.
    """
    return _URL_RE.sub(_redact_url_match, text)


__all__ = [
    "REDACTOR_FAILED",
    "TRANSPORT_LOGGERS",
    "URL_REDACTION",
    "RecordScope",
    "RedactionRegistrations",
    "install_record_redaction",
    "redact_url_userinfo",
    "redact_urls_in_text",
    "redaction_registrations",
    "register_record_redactor",
    "register_transport_redaction",
    "restore_redaction_registrations",
]
