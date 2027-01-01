"""The kit's process log-redaction registries and URL redaction helpers.

Every redactor here is a neutral synthetic one (it masks ``SYNTH-<word>``), so the
registries are proven usable by any feature, not shaped after one.
"""

from __future__ import annotations

import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpcore
import httpcore2
import httpx
import httpx2
import pytest
from uvicorn.logging import AccessFormatter

from tai42_kit.logging import (
    REDACTOR_FAILED,
    TRANSPORT_LOGGERS,
    URL_REDACTION,
    install_record_redaction,
    redact_url_userinfo,
    redact_urls_in_text,
    redaction,
    redaction_registrations,
    register_record_redactor,
    register_transport_redaction,
    restore_redaction_registrations,
)
from tai42_kit.logging.logger import AccessLogQueryMaskingFilter

_SYNTH_RE = re.compile(r"SYNTH-\w+")


def _mask_synth(text: str) -> str:
    return _SYNTH_RE.sub("SYNTH-<masked>", text)


def _raise(_text: str) -> str:
    raise RuntimeError("redactor exploded")


@pytest.fixture(autouse=True)
def _isolated_redaction_state(monkeypatch: pytest.MonkeyPatch):
    """Give every test the stock record factory, empty registries, the embed scope and no transport filter."""
    saved_factory = logging.getLogRecordFactory()

    def strip_transport_filters() -> None:
        for name in TRANSPORT_LOGGERS:
            target = logging.getLogger(name)
            for existing in [f for f in target.filters if isinstance(f, redaction._TransportRedactionFilter)]:
                target.removeFilter(existing)

    logging.setLogRecordFactory(logging.LogRecord)
    monkeypatch.setattr(redaction, "_SCOPE", "tai")
    monkeypatch.setattr(redaction, "_RECORD_REDACTORS", redaction._Registry())
    monkeypatch.setattr(redaction, "_TRANSPORT_REDACTORS", redaction._Registry())
    strip_transport_filters()
    try:
        yield
    finally:
        logging.setLogRecordFactory(saved_factory)
        strip_transport_filters()


def _make(name: str, msg: str, args: object = None, **kwargs: object) -> logging.LogRecord:
    """A record built through the live process record factory, as ``Logger.makeRecord`` does."""
    return logging.getLogRecordFactory()(name, logging.INFO, __file__, 1, msg, args, None, **kwargs)


def _register_synth() -> None:
    register_record_redactor("synthetic", markers=("SYNTH-",), redact=_mask_synth)


# --- record redaction -------------------------------------------------------------


def test_registration_alone_installs_nothing():
    _register_synth()
    assert logging.getLogRecordFactory() is logging.LogRecord
    assert _make("tai42_x", "SYNTH-secret").getMessage() == "SYNTH-secret"


def test_tai_scope_scrubs_msg_and_args_of_a_tai_family_logger():
    _register_synth()
    install_record_redaction()
    record = _make("tai42_x", "token %s seen", ("SYNTH-secret",))
    assert record.getMessage() == "token SYNTH-<masked> seen"
    # The record is rendered once and its args cleared, so no formatter re-interpolates the source.
    assert record.args is None


def test_tai_scope_scrubs_exc_text_and_stack_info():
    _register_synth()
    install_record_redaction()
    try:
        raise ValueError("SYNTH-in-exception")
    except ValueError:
        exc_info = sys.exc_info()
    record = logging.getLogRecordFactory()(
        "tai42_x", logging.ERROR, __file__, 1, "failed", None, exc_info, sinfo="Stack: SYNTH-instack"
    )
    assert record.exc_text is not None
    assert "SYNTH-in-exception" not in record.exc_text
    assert "SYNTH-<masked>" in record.exc_text
    assert record.stack_info == "Stack: SYNTH-<masked>"
    # The handler's formatter reuses the redacted exc_text verbatim.
    assert "SYNTH-in-exception" not in logging.Formatter().format(record)


def test_a_handler_that_formats_the_exception_itself_prints_it_masked():
    _register_synth()
    install_record_redaction()
    try:
        raise ValueError("SYNTH-in-exception")
    except ValueError:
        exc_info = sys.exc_info()
    record = logging.getLogRecordFactory()("tai42_x", logging.ERROR, __file__, 1, "failed", None, exc_info)
    assert record.exc_info is not None
    printed = logging.Formatter().formatException(record.exc_info)
    assert "SYNTH-in-exception" not in printed
    assert "ValueError: SYNTH-<masked>" in printed


def test_a_marker_free_exception_is_not_rendered():
    _register_synth()
    install_record_redaction()
    try:
        raise ValueError("nothing to hide")
    except ValueError:
        exc_info = sys.exc_info()
    record = logging.getLogRecordFactory()("tai42_x", logging.ERROR, __file__, 1, "failed", None, exc_info)
    assert record.exc_text is None


def test_tai_scope_leaves_a_host_logger_record_untouched():
    _register_synth()
    install_record_redaction()
    assert _make("hostapp", "SYNTH-secret").getMessage() == "SYNTH-secret"


@pytest.mark.parametrize(
    "name", ["tai", "mcp", "fastmcp", "tai42_kit", "tai42.child", "tai.embed", "mcp.shared.session", "fastmcp.x"]
)
def test_tai_scope_covers_the_tai_logger_family(name: str):
    _register_synth()
    install_record_redaction()
    assert _make(name, "SYNTH-secret").getMessage() == "SYNTH-<masked>"


@pytest.mark.parametrize("name", ["hostapp", "taix", "mcpserver", "tai42", "fastmcpish", "root"])
def test_tai_scope_excludes_other_loggers(name: str):
    _register_synth()
    install_record_redaction()
    assert _make(name, "SYNTH-secret").getMessage() == "SYNTH-secret"


def test_process_scope_scrubs_every_logger():
    _register_synth()
    install_record_redaction("process")
    assert _make("tai42_x", "SYNTH-a").getMessage() == "SYNTH-<masked>"
    assert _make("hostapp", "SYNTH-b").getMessage() == "SYNTH-<masked>"


def test_a_later_tai_install_never_narrows_the_process_scope():
    _register_synth()
    install_record_redaction()
    install_record_redaction("process")
    install_record_redaction("tai")
    assert _make("hostapp", "SYNTH-b").getMessage() == "SYNTH-<masked>"


def test_an_unknown_scope_is_refused():
    with pytest.raises(ValueError, match="scope must be one of"):
        install_record_redaction("everything")  # pyright: ignore[reportArgumentType] - no scope has the name


def test_installing_twice_stacks_nothing():
    calls: list[str] = []

    def counting(text: str) -> str:
        calls.append(text)
        return _mask_synth(text)

    register_record_redactor("synthetic", markers=("SYNTH-",), redact=counting)
    install_record_redaction()
    first = logging.getLogRecordFactory()
    install_record_redaction()
    assert logging.getLogRecordFactory() is first
    _make("tai42_x", "SYNTH-once")
    assert calls == ["SYNTH-once"]


def test_install_chains_the_prior_factory():
    seen: list[str] = []

    def prior(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = logging.LogRecord(*args, **kwargs)
        seen.append(record.name)
        return record

    logging.setLogRecordFactory(prior)
    _register_synth()
    install_record_redaction()
    assert _make("tai42_x", "SYNTH-a").getMessage() == "SYNTH-<masked>"
    assert seen == ["tai42_x"]


def test_registering_by_the_same_name_replaces():
    _register_synth()
    register_record_redactor("synthetic", markers=("SYNTH-",), redact=lambda text: "replaced")
    install_record_redaction()
    assert _make("tai42_x", "SYNTH-a").getMessage() == "replaced"


def test_every_matching_redactor_applies_and_a_marker_free_one_does_not():
    _register_synth()
    register_record_redactor("other", markers=("OTHER-",), redact=lambda text: text.replace("OTHER-x", "OTHER-*"))
    register_record_redactor("never", markers=("ABSENT",), redact=_raise)
    install_record_redaction()
    assert _make("tai42_x", "SYNTH-a and OTHER-x").getMessage() == "SYNTH-<masked> and OTHER-*"


def test_a_marker_beside_an_apostrophe_is_found_as_the_text_is_printed():
    register_record_redactor("quoted", markers=("'token'",), redact=lambda text: text.replace("s3cret", "***"))
    install_record_redaction()
    mapping = str({"note": "it's here", "token": "s3cret"})
    assert "'token'" not in str((mapping,))  # its repr escapes the marker's quotes
    record = _make("tai42_x", "config %s", (mapping,))
    assert "s3cret" not in record.getMessage()
    assert "it's here" in record.getMessage()


def test_a_marker_only_in_an_argument_the_text_leaves_out_still_masks():
    _register_synth()
    install_record_redaction()
    record = _make("tai42_x", "step %(step)s", ({"step": 1, "extra": "SYNTH-secret"},))
    assert record.getMessage() == "step 1"
    assert record.args is None


def test_an_access_record_keeps_its_args_and_its_line():
    _register_synth()
    install_record_redaction("process")
    path = "/cb?code=ONE-TIME&note=SYNTH-secret"
    record = _make("uvicorn.access", '%s - "%s %s HTTP/%s" %d', ("10.0.0.9:5", "GET", path, "1.1", 200))
    assert record.args == ("10.0.0.9:5", "GET", "/cb?code=ONE-TIME&note=SYNTH-<masked>", "1.1", 200)

    AccessLogQueryMaskingFilter().filter(record)
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(record)
    assert line == '10.0.0.9:5 - "GET /cb?code=<redacted>&note=<redacted> HTTP/1.1" 200 OK'


def test_a_marker_free_record_keeps_its_lazy_args():
    _register_synth()
    install_record_redaction()
    record = _make("tai42_x", "value %s", ("plain",))
    assert record.args == ("plain",)


def test_a_raising_record_redactor_fails_closed():
    register_record_redactor("broken", markers=("SYNTH-",), redact=_raise)
    install_record_redaction()
    record = _make("tai42_x", "SYNTH-%s", ("secret",), sinfo="stack")
    assert record.msg == REDACTOR_FAILED
    assert record.args is None
    assert record.exc_info is None
    assert record.exc_text is None
    assert record.stack_info is None


def test_a_raising_repr_during_detection_fails_closed():
    class _Boom:
        def __repr__(self) -> str:
            raise RuntimeError("repr exploded")

    _register_synth()
    install_record_redaction()
    record = _make("tai42_x", "value %r", (_Boom(),))
    assert record.msg == REDACTOR_FAILED
    assert record.args is None


@pytest.mark.parametrize("marker", [None, ""])
def test_a_marker_that_is_not_a_non_empty_string_is_refused(marker: object):
    expected = f"record redactor 'bad': every marker must be a non-empty string, got {marker!r}"
    with pytest.raises(ValueError, match=f"^{re.escape(expected)}$"):
        register_record_redactor(
            "bad",
            markers=("SYNTH-", marker),  # pyright: ignore[reportArgumentType] - ``None`` is one of the refused markers
            redact=_mask_synth,
        )


def test_a_record_redactor_without_markers_is_refused():
    with pytest.raises(ValueError, match="record redactor 'bad': at least one marker is required"):
        register_record_redactor("bad", markers=(), redact=_mask_synth)


# --- transport redaction ----------------------------------------------------------


def test_transport_redaction_masks_both_transport_loggers(caplog: pytest.LogCaptureFixture):
    register_transport_redaction("synthetic", markers=("SYNTH-",), redact=_mask_synth)
    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx").info('HTTP Request: %s %s "%s"', "GET", "https://h/SYNTH-a", "OK")
        logging.getLogger("httpcore").info("connect url=%s", "https://h/SYNTH-b")
    assert "SYNTH-a" not in caplog.text
    assert "SYNTH-b" not in caplog.text
    assert 'HTTP Request: GET https://h/SYNTH-<masked> "OK"' in caplog.text
    assert all(record.args is None for record in caplog.records)


@pytest.mark.parametrize("name", ["httpcore.http11", "httpcore.connection", "httpx2", "httpcore2.http11"])
def test_transport_redaction_masks_a_debug_record_of_every_transport_logger(
    name: str, caplog: pytest.LogCaptureFixture
):
    register_transport_redaction("synthetic", markers=("SYNTH-",), redact=_mask_synth)
    with caplog.at_level(logging.DEBUG, logger=name):
        logging.getLogger(name).debug("receive_response_headers.complete location=%r", "https://h/SYNTH-a")
    assert "https://h/SYNTH-<masked>" in caplog.text
    assert "SYNTH-a" not in caplog.text


def test_the_transport_loggers_are_every_logger_the_http_libraries_log_on():
    declared: set[str] = set()
    for library in (httpx, httpx2, httpcore, httpcore2):
        for source in Path(str(library.__file__)).parent.rglob("*.py"):
            declared.update(re.findall(r'getLogger\("([^"]+)"\)', source.read_text(encoding="utf-8")))
    assert declared <= set(TRANSPORT_LOGGERS)


def test_transport_redaction_leaves_other_loggers_and_clean_records(caplog: pytest.LogCaptureFixture):
    register_transport_redaction("synthetic", markers=("SYNTH-",), redact=_mask_synth)
    with caplog.at_level(logging.INFO):
        logging.getLogger("hostapp").info("SYNTH-host")
        logging.getLogger("httpx").info("plain %s", "value")
    assert "SYNTH-host" in caplog.text
    assert caplog.records[1].args == ("value",)


def test_transport_install_is_idempotent():
    register_transport_redaction("synthetic", markers=("SYNTH-",), redact=_mask_synth)
    register_transport_redaction("other", markers=("OTHER-",), redact=lambda text: text)
    for name in TRANSPORT_LOGGERS:
        filters = [f for f in logging.getLogger(name).filters if isinstance(f, redaction._TransportRedactionFilter)]
        assert len(filters) == 1


def test_a_raising_transport_redactor_fails_closed(caplog: pytest.LogCaptureFixture):
    register_transport_redaction("broken", markers=("SYNTH-",), redact=_raise)
    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx").info("url=%s", "https://h/SYNTH-a")
    assert "SYNTH-a" not in caplog.text
    assert caplog.records[0].getMessage() == REDACTOR_FAILED


def test_a_transport_marker_that_is_not_a_non_empty_string_is_refused():
    expected = "transport redactor 'bad': every marker must be a non-empty string, got ''"
    with pytest.raises(ValueError, match=f"^{re.escape(expected)}$"):
        register_transport_redaction("bad", markers=("",), redact=_mask_synth)


# --- the registrations taken and put back -----------------------------------------


def _mask_all(_text: str) -> str:
    return "<all masked>"


def test_a_restore_gives_the_record_redactors_back_as_they_were_taken():
    _register_synth()
    install_record_redaction()
    before = redaction_registrations()
    register_record_redactor("synthetic", markers=("OTHER-",), redact=_mask_all)
    register_record_redactor("later", markers=("LATER-",), redact=_mask_all)

    restore_redaction_registrations(before)

    assert _make("tai42_x", "SYNTH-secret").getMessage() == "SYNTH-<masked>"
    assert _make("tai42_x", "OTHER-a LATER-b").getMessage() == "OTHER-a LATER-b"


def test_a_restore_gives_the_transport_redactors_back_as_they_were_taken(caplog: pytest.LogCaptureFixture):
    register_transport_redaction("synthetic", markers=("SYNTH-",), redact=_mask_synth)
    before = redaction_registrations()
    register_transport_redaction("synthetic", markers=("OTHER-",), redact=_mask_all)
    register_transport_redaction("later", markers=("LATER-",), redact=_mask_all)

    restore_redaction_registrations(before)

    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx").info("SYNTH-secret")
        logging.getLogger("httpx").info("OTHER-a LATER-b")
    assert [record.getMessage() for record in caplog.records] == ["SYNTH-<masked>", "OTHER-a LATER-b"]


# --- URL redaction ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://u:p@h/x", f"https://{URL_REDACTION}@h/x"),
        ("redis://user:pw@host:6379/0", f"redis://{URL_REDACTION}@host:6379/0"),
        ("redis://:pw@host:6379/0", f"redis://{URL_REDACTION}@host:6379/0"),
        ("https://u:p@ss@h/x?y=1", f"https://{URL_REDACTION}@h/x?y=1"),
        ("https://u@h", f"https://{URL_REDACTION}@h"),
        ("https://u:p@h?q=1", f"https://{URL_REDACTION}@h?q=1"),
        ("https://u:p@h#frag", f"https://{URL_REDACTION}@h#frag"),
        ("https://h?e=a@b", "https://h?e=a@b"),
        ("https://h/p@q", "https://h/p@q"),
        ("https://h#a@b", "https://h#a@b"),
        ("https://h/x", "https://h/x"),
        ("u:p@h/x", f"{URL_REDACTION}@h/x"),
        ("user:password@host:8080", f"{URL_REDACTION}@host:8080"),
        ("user:p@ss@host:8080", f"{URL_REDACTION}@host:8080"),
        ("//user:password@host:8080", f"//{URL_REDACTION}@host:8080"),
        ("host:8080/p@q", "host:8080/p@q"),
        ("https://relay/https://u:p@h/x", f"https://relay/https://{URL_REDACTION}@h/x"),
        ("", ""),
    ],
)
def test_redact_url_userinfo(url: str, expected: str):
    assert redact_url_userinfo(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://user:se#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:se/cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:se?cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://:se#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:s:1#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:p@s:se#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:se#cr@et@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:99999#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:" + "9" * 5000 + "#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("user:se#cret@h:8080", f"{URL_REDACTION}@h:8080"),
        ("//user:se#cret@h:8080", f"//{URL_REDACTION}@h:8080"),
        ("http://user:#cret@h", f"http://{URL_REDACTION}@h"),
        ("http://user:/cret@h", f"http://{URL_REDACTION}@h"),
        ("http://user:?cret@h", f"http://{URL_REDACTION}@h"),
        ("http://user:#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:/cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://user:?cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://:#cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://:/cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://:?cret@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("http://:#cret@h", f"http://{URL_REDACTION}@h"),
        ("http://:/cret@h", f"http://{URL_REDACTION}@h"),
        ("http://:?cret@h", f"http://{URL_REDACTION}@h"),
        ("http://user://cr/et@h:8080", f"http://{URL_REDACTION}@h:8080"),
        ("user:#cret@h:8080", f"{URL_REDACTION}@h:8080"),
        ("//user:/cret@h:8080", f"//{URL_REDACTION}@h:8080"),
        ("http://u:p@h1:80,http://user:#cret@h2/x", f"http://{URL_REDACTION}@h1:80,http://{URL_REDACTION}@h2/x"),
        # A colon with no port after it reads as an empty password's start, so the host is masked with it.
        ("http://h:/p@q", f"http://{URL_REDACTION}@q"),
        ("http://u:p@h1:80,http://user:se#cret@h2/x", f"http://{URL_REDACTION}@h1:80,http://{URL_REDACTION}@h2/x"),
        # A port follows the host, or no colon does: an address as it should be, its later "@" no password's end.
        ("http://h:8080/p@q", "http://h:8080/p@q"),
        ("http://[::1]:80/p@q", "http://[::1]:80/p@q"),
        ("http://[::1]/p@q", "http://[::1]/p@q"),
        ("http://user:12#cret@h", "http://user:12#cret@h"),
        ("http://h1:80,http://u:p@h2:81", f"http://h1:80,http://{URL_REDACTION}@h2:81"),
        # No "@" follows: nothing is a password.
        ("http://h:99999/x", "http://h:99999/x"),
        ("http://h:/x", "http://h:/x"),
    ],
)
def test_redact_url_userinfo_masks_a_password_that_ends_the_authority(url: str, expected: str):
    assert redact_url_userinfo(url) == expected


@pytest.mark.parametrize("sign", ["#", "/", "?"])
@pytest.mark.parametrize("user", ["user", ""])
@pytest.mark.parametrize("port", [":8080", ""])
def test_redact_urls_in_text_masks_a_password_that_starts_with_a_sign_ending_the_authority(
    sign: str, user: str, port: str
):
    assert redact_urls_in_text(f"tried http://{user}:{sign}cret@h{port} then http://h2/y") == (
        f"tried http://{URL_REDACTION}@h{port} then http://h2/y"
    )


def test_redact_urls_in_text_masks_a_password_that_ends_the_authority():
    text = "tried http://user:se?key=cret@h:8080/x?t=tok then http://h2/y"
    assert redact_urls_in_text(text) == (f"tried http://{URL_REDACTION}@h:8080/x?t={URL_REDACTION} then http://h2/y")


def test_redact_urls_in_text_masks_userinfo_and_query_values():
    text = "probe failed: GET https://u:p@h/x?token=abc&flag&k=v#frag then retried http://h2/y"
    assert redact_urls_in_text(text) == (
        f"probe failed: GET https://{URL_REDACTION}@h/x?token={URL_REDACTION}&flag&k={URL_REDACTION}#frag "
        "then retried http://h2/y"
    )


def test_redact_urls_in_text_keeps_the_last_at_of_the_authority():
    assert redact_urls_in_text("see https://u:p@ss@h/x") == f"see https://{URL_REDACTION}@h/x"


@pytest.mark.parametrize("joint", [",", ";", "|", "/", "-", "'", "#", "?", "/x?"])
def test_redact_urls_in_text_masks_both_addresses_of_a_joined_pair(joint: str):
    masked = redact_urls_in_text(f"tried https://u1:first@h1{joint}https://u2:second@h2/y?t=tok failed")
    assert masked == f"tried https://{URL_REDACTION}@h1{joint}https://{URL_REDACTION}@h2/y?t={URL_REDACTION} failed"


def test_redact_urls_in_text_masks_the_query_of_an_address_joined_after_a_fragment():
    masked = redact_urls_in_text("https://h1/x?a=one#top,https://u:p@h2/y?b=two&c=three#end")
    assert masked == (
        f"https://h1/x?a={URL_REDACTION}#top,https://{URL_REDACTION}@h2/y?b={URL_REDACTION}&c={URL_REDACTION}#end"
    )


def test_redact_urls_in_text_masks_an_address_given_as_a_query_value_whole():
    masked = redact_urls_in_text("https://h/cb?next=https://u:p@h2/hook/secret-path&k=v")
    assert masked == f"https://h/cb?next={URL_REDACTION}&k={URL_REDACTION}"


def test_redact_urls_in_text_masks_a_password_and_a_query_value_that_hold_an_apostrophe():
    text = "connect to https://user:pa'ss@h/x?key=it's+secret failed"
    assert redact_urls_in_text(text) == f"connect to https://{URL_REDACTION}@h/x?key={URL_REDACTION} failed"


def test_redact_urls_in_text_keeps_the_quote_that_closes_an_address():
    text = "Client error for url 'https://u:p@h/x?key=v' and 'http://h2/y'"
    assert redact_urls_in_text(text) == (
        f"Client error for url 'https://{URL_REDACTION}@h/x?key={URL_REDACTION}' and 'http://h2/y'"
    )


def test_redact_urls_in_text_leaves_non_url_text_untouched():
    text = "user@example plain words key=value ?q=1"
    assert redact_urls_in_text(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "a" * 200_000,  # scheme-valid characters never followed by "://"
        "a://" + "'" * 200_000,
        "http://h" + "a" * 200_000,
        "a://#" * 40_000,
        "a://h:x#" * 40_000,
        "a://h:1" + "-a" * 100_000,
        "a://h" + "-a" * 100_000 + "://",
        "a://h:" + "0" * 200_000,
    ],
)
def test_redact_urls_in_text_scans_an_adversarial_run_linearly(text: str):
    started = time.process_time()
    assert redact_urls_in_text(text) == text
    assert time.process_time() - started < 2.0
