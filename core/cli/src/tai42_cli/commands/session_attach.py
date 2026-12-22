"""``tai session attach`` — a session's events as they arrive, typed lines sent as messages, Ctrl-C as the stop.

The main thread alone prints, keeps the cursor and decides; it runs, one at a time, the acts the other
threads hand it. One thread reads the event stream, one the typed lines, and each stop is written on its
own, so a Ctrl-C is acted on while any of them waits.
"""

from __future__ import annotations

import json
import math
import queue
import shutil
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from typing import Annotated, Final, NoReturn

import click
import httpx
import typer

from tai42_cli.client import ApiClient, ApiError, ConflictError
from tai42_cli.commands._common import app_context, covers, print_frame, seg
from tai42_cli.commands._session_cursor import SessionCursor
from tai42_cli.commands._session_event_lines import SessionEventLines, session_line_start
from tai42_cli.commands._session_reconnect import (
    DEFAULT_RECONNECT_ATTEMPTS,
    DEFAULT_RECONNECT_INTERVAL_SECONDS,
    RECONNECT_ATTEMPTS_ENV,
    RECONNECT_INTERVAL_ENV,
    resolve_reconnect_attempts,
    resolve_reconnect_interval,
)
from tai42_cli.render import strip_control_keeping_lines

#: The events after which a session runs no turn.
_NO_TURN_AFTER: Final = frozenset({"session.expired", "session.closed"})

#: What a proxy answers while the server behind it is away.
_SERVER_AWAY: Final = frozenset({502, 503})


def _is_server_away(failure: httpx.TransportError | ApiError) -> bool:
    """Whether a request's ``failure`` says the server could not be reached, not that it refused."""
    return isinstance(failure, httpx.TransportError) or failure.status_code in _SERVER_AWAY


class _Stop:
    """A stop this attach wrote: open from its write until an event that can only follow it is printed.

    The stopped turn ran when the server answered, so its end and any later turn were in no log before the write.
    """

    def __init__(self) -> None:
        """Open the stop, its turn not answered yet."""
        self._turn: int | None = None
        self._last_turn_over: float = -1

    def answered(self, turn: int) -> None:
        """Name the turn the server stops."""
        self._turn = turn

    def printed(self, event: str, turn: int) -> None:
        """Take in an event printed since the write: the turns it tells are over."""
        over = turn if event == "turn.ended" else turn - 1
        self._last_turn_over = math.inf if event in _NO_TURN_AFTER else max(self._last_turn_over, over)

    @property
    def confirmed(self) -> bool:
        """Whether the server answered with the turn it stops, or the session was seen to run no turn any more."""
        return self._turn is not None or self._last_turn_over == math.inf

    @property
    def ended(self) -> bool:
        """Whether the turn the server stops is over."""
        return self._turn is not None and self._turn <= self._last_turn_over


@contextmanager
def _cursor_errors(cursor: SessionCursor) -> Iterator[None]:
    """Turn a failure of the cursor's file into the command's error, naming the file."""
    try:
        yield
    except OSError as exc:
        raise click.ClickException(f"cannot keep the attach's place in {str(cursor.path)!r}: {exc}") from exc


@contextmanager
def _each_interrupt(act: Callable[[], None]) -> Iterator[None]:
    """Call ``act`` at each Ctrl-C of the block, from a thread of its own.

    A signal's Python handler runs only between two steps of the main thread, so one that comes just before the
    main thread waits would be held until the wait ends; the wakeup descriptor is written at once.
    """
    reader, writer = socket.socketpair()
    writer.setblocking(False)

    def watch() -> None:
        with reader:
            while number := reader.recv(1):
                if number[0] == signal.SIGINT:
                    act()

    threading.Thread(target=watch, daemon=True).start()
    with writer:
        wakeup = signal.set_wakeup_fd(writer.fileno())
        handler = signal.signal(signal.SIGINT, lambda *_: None)
        try:
            yield
        finally:
            signal.signal(signal.SIGINT, handler)
            signal.set_wakeup_fd(wakeup)


class _Attach:
    """One run of the attach, from its first connection until it is left, the session is closed or it fails."""

    def __init__(
        self,
        client: ApiClient,
        session_id: str,
        cursor: SessionCursor,
        *,
        json_output: bool,
        reconnect_interval: float,
        reconnect_attempts: int,
    ) -> None:
        """Attach to ``session_id`` through ``client`` after the place ``cursor`` holds; nothing is sent yet."""
        self._client = client
        self._route = f"/api/sessions/{seg(session_id)}"
        self._cursor = cursor
        self._json_output = json_output
        self._reconnect_interval = reconnect_interval
        self._reconnect_attempts = reconnect_attempts
        self._acts: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._frame_taken = threading.Semaphore(0)
        self._lines = SessionEventLines(line_start=session_line_start)
        with _cursor_errors(cursor):
            self._last_id = cursor.read()
        self._connected = False
        self._attempts = 0
        self._closed = False
        self._stop: _Stop | None = None
        self._leaving = False

    def run(self) -> NoReturn:
        """Print the session's events and serve the terminal; the exit is raised."""
        with _each_interrupt(partial(self._acts.put, self._interrupted)):
            try:
                self._start(partial(self._read_stream, 0))
                if sys.stdin.isatty():
                    self._start(self._send_typed_lines)
                while True:
                    self._acts.get()()
            finally:
                self._end_open_line()

    def _start(self, work: Callable[[], None]) -> None:
        """Run ``work`` on a thread of its own; what it raises ends the attach."""

        def run() -> None:
            try:
                work()
            except Exception as exc:
                self._acts.put(partial(self._fail, exc))

        threading.Thread(target=run, daemon=True).start()

    def _fail(self, failure: Exception) -> NoReturn:
        raise failure

    # The stream.

    def _read_stream(self, delay: float) -> None:
        """Read one connection's frames, ``delay`` seconds from now, and hand over each and the connection's end."""
        time.sleep(delay)
        headers = {} if self._last_id is None else {"Last-Event-ID": self._last_id}
        opened = math.inf
        try:
            with self._client.open_stream("GET", f"{self._route}/events", headers=headers) as frames:
                opened = time.monotonic()
                self._connected = True
                for frame in frames:
                    self._acts.put(partial(self._print, *frame))
                    self._frame_taken.acquire()
        except (httpx.TransportError, ApiError) as exc:
            if not (self._connected and _is_server_away(exc)):
                raise
            ended_whole = False
        else:
            ended_whole = True
        open_seconds = time.monotonic() - opened
        if ended_whole and (self._closed or self._session_is_closed()):
            self._acts.put(self._finish)
        else:
            self._acts.put(partial(self._reconnect, open_seconds))

    def _session_is_closed(self) -> bool:
        """Whether the session whose stream ended is closed; a refusal raises.

        A server that is away decides nothing: the reconnect counts as an attempt.
        """
        try:
            return self._client.get(self._route)["state"] == "closed"
        except (httpx.TransportError, ApiError) as exc:
            if not _is_server_away(exc):
                raise
            return False

    def _print(self, event: str | None, data: str, frame_id: str | None) -> None:
        frame = json.loads(data)
        if self._json_output:
            print_frame(event, data, frame_id)
        else:
            typer.echo(self._lines.print_of(frame, columns=shutil.get_terminal_size().columns), nl=False)
        if frame_id is not None:
            with _cursor_errors(self._cursor):
                self._cursor.write(frame_id)
            self._last_id = frame_id
        self._closed = self._closed or frame["event"] == "session.closed"
        if self._stop is not None:
            self._stop.printed(frame["event"], frame["turn"])
            self._settle(self._stop)
        self._frame_taken.release()

    def _finish(self) -> NoReturn:
        with _cursor_errors(self._cursor):
            self._cursor.discard()
        raise typer.Exit

    def _reconnect(self, open_seconds: float) -> None:
        if open_seconds >= self._reconnect_interval:
            self._attempts = 0
        if self._attempts == self._reconnect_attempts:
            self._say(f"connection lost after {self._attempts} attempts")
            raise typer.Exit(1)
        self._attempts += 1
        self._start(partial(self._read_stream, self._reconnect_interval))

    # The terminal.

    def _send_typed_lines(self) -> None:
        for line in sys.stdin:
            text = line.rstrip("\n")
            if not text:
                continue
            try:
                self._client.post(f"{self._route}/input", json={"text": text})
            except (ApiError, httpx.TransportError) as exc:
                self._acts.put(partial(self._say, str(exc)))

    def _interrupted(self) -> None:
        """One Ctrl-C: the stop where none is open, else the detach, which waits until the stop is confirmed."""
        if self._stop is None:
            self._stop = _Stop()
            self._start(partial(self._write_stop, self._stop))
        elif self._leaving:
            self._say("left before the stop was confirmed; the turn may still be running")
            raise typer.Exit(1)
        else:
            self._leaving = True
            self._settle(self._stop)
            self._say("waiting for the stop to be confirmed; press Ctrl-C again to leave now")

    def _write_stop(self, stop: _Stop) -> None:
        try:
            turn = self._client.post(f"{self._route}/stop")["turn"]
        except ConflictError as exc:
            self._acts.put(partial(self._detach_with_nothing_to_stop, str(exc)))
        else:
            self._acts.put(partial(self._stop_answered, stop, turn))

    def _detach_with_nothing_to_stop(self, refusal: str) -> NoReturn:
        self._say(refusal)
        raise typer.Exit

    def _stop_answered(self, stop: _Stop, turn: int) -> None:
        stop.answered(turn)
        self._settle(stop)

    def _settle(self, stop: _Stop) -> None:
        """Act on what ``stop`` has come to: a detach that waits for it leaves, and a stop that ended is dropped."""
        if self._leaving and stop.confirmed:
            if self._closed:
                self._finish()
            raise typer.Exit
        if stop.ended:
            self._stop = None

    def _say(self, text: str) -> None:
        """A line of the attach's own, on stderr."""
        self._end_open_line()
        typer.echo(strip_control_keeping_lines(text), err=True)

    def _end_open_line(self) -> None:
        typer.echo(self._lines.end_open_line(), nl=False)


_ATTACH_HELP = (
    "Attach to a session: print its events as they arrive, send each typed line as a message, Ctrl-C once to stop the "
    "turn, twice to detach.\n\n"
    "Example: ``tai session attach <id>``"
)


@covers(("GET", "/api/sessions/{session_id}/events"))
def attach_session(
    ctx: typer.Context,
    session_id: Annotated[str, typer.Argument(help="Session id.")],
    from_start: Annotated[
        bool, typer.Option("--from-start", help="Print the session's whole history again, not only what is new.")
    ] = False,
    reconnect_interval: Annotated[
        float | None,
        typer.Option(
            "--reconnect-interval",
            metavar="SECONDS",
            help="Seconds between two reconnects after a lost connection. Resolved: this flag -> "
            f"{RECONNECT_INTERVAL_ENV} -> {DEFAULT_RECONNECT_INTERVAL_SECONDS:g}.",
        ),
    ] = None,
    reconnect_attempts: Annotated[
        int | None,
        typer.Option(
            "--reconnect-attempts",
            metavar="N",
            help="Reconnects in a row before the attach gives up. Resolved: this flag -> "
            f"{RECONNECT_ATTEMPTS_ENV} -> {DEFAULT_RECONNECT_ATTEMPTS}.",
        ),
    ] = None,
) -> None:
    """Run the attach; the command's help is ``_ATTACH_HELP``."""
    ctx_obj = app_context(ctx)
    interval = resolve_reconnect_interval(reconnect_interval)
    attempts = resolve_reconnect_attempts(reconnect_attempts)
    cursor = SessionCursor(ctx_obj.server_url, session_id)
    if from_start:
        with _cursor_errors(cursor):
            cursor.discard()
    with ctx_obj.client() as client:
        _Attach(
            client,
            session_id,
            cursor,
            json_output=ctx_obj.json_output,
            reconnect_interval=interval,
            reconnect_attempts=attempts,
        ).run()


def register(app: typer.Typer) -> None:
    """Add the ``attach`` command to the family's ``app``."""
    app.command("attach", help=_ATTACH_HELP)(attach_session)


__all__ = ["register"]
