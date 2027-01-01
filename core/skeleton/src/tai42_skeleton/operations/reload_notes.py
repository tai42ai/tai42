"""The words the operations that reload the fleet share: each description is read alone, so each says them.

A note that opens a paragraph of its own begins with an empty line.
"""

from __future__ import annotations

from typing import Final

from tai42_skeleton.operations.listing_failure import MCP_SERVER_NOT_LOADED_CODE, MCP_SERVER_STARTING_CODE

#: What becomes of the MCP session an operation that reloads every worker was called on.
CALLING_SESSION_ENDS: Final = """
Called over MCP, the reload answers on the session that called it and then retires that session with
the generation it ran on: a later call on the same session fails (streamable HTTP answers it 404,
and an SSE session's stream closes), so the client starts a new session to go on."""

#: The same of an operation that takes ``targets``.
CALLING_SESSION_ENDS_WHERE_TARGETED: Final = """
Called over MCP on a worker the reload applies to (no ``targets``, or ``targets`` naming that
worker), the reload answers on the session that called it and then retires that session with the
generation it ran on: a later call on the same session fails (streamable HTTP answers it 404, and an
SSE session's stream closes), so the client starts a new session to go on. When ``targets`` leave
that worker out, nothing reloads there and the session keeps working."""

#: What a soft restart's reply says of each worker, and which of them are then restarted.
RELOADED_WORKERS_ARE_RESTARTED: Final = """
An applied worker's payload is ``{status: "ok", env_keys, awaiting_respawn}``; a worker whose
reload was refused at its epoch build (the build discarded before its swap) replies ``failed``
with ``{status: "discarded", awaiting_respawn}``, serving its previous epoch with that drift
standing; any other failed reload, a failed discard among them, carries no payload.
``awaiting_respawn`` names the recycle-class keys whose value now differs from the one that
worker bound (at boot, or when the plugin that declares them was loaded) — the soft restart
carries every hot key in place, and those keys take effect only on a restart. Once the reports
are in, every worker the reload addressed that names such a key is restarted one at a time
through the deployment's supervisor, except a worker whose reload was refused at its epoch
build: the stored config did not build on it and a restart may fail the same way, so it keeps
serving its current config and is named in ``awaiting_respawn``. Any worker other than this one
whose state is unknown (its reload failed otherwise or did not finish, it has no row, its reply
carries no ``awaiting_respawn`` list, or the bus was unreachable) is asked once it is ready and
restarted unless its reply confirms it clean or states a refused build (its restart then
withheld); the workers that confirmed none are left running. This worker is never asked: when
its own state is unknown, it needs its own restart. ``recycle`` reports that roll (``null`` when
the roll had no worker to visit: every addressed worker confirmed no recycle-class key, or the
only ones naming one were refused at their epoch build) and ``awaiting_respawn`` the workers
still awaiting a respawn after it. When this worker needs its own restart and the roll
converged, it exits gracefully once the reply is answered and its supervisor starts it again. A
soft restart run under a bound the roll's waits can outlast (a dispatched job's budget, an armed
turn budget) runs no roll itself: it hands the roll to the bus member it acts for, which carries
it out after the reply and departs itself last, once the roll converged, when it needs its own
restart; ``roll_deferred`` is then ``true``, ``roll_deferred_to`` names that member, ``recycle`` is ``null`` and
``awaiting_respawn`` empty, the roll not judged in this reply. Otherwise ``roll_deferred`` is
``false`` and ``roll_deferred_to`` ``null``."""


def unpicking_a_used_tool_is_refused(undone: str) -> str:
    """The refusals of an env write that would unpick a used tool; ``undone`` is what each comes before."""
    return f"""\
An ``mcp`` selection list whose ``!ENV`` marker would resolve so that a tool something still
uses stops being picked is refused with a 409 naming the holders, a 503 with ``code``
``{MCP_SERVER_STARTING_CODE}`` while the server's start is in progress or ``{MCP_SERVER_NOT_LOADED_CODE}``
while this worker has not loaded the server, or a 502 with the recorded cause when this worker
holds no listing for the server and its last start or bind failed, before anything is {undone}."""
