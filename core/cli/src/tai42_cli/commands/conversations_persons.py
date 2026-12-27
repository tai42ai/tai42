"""``tai conversations`` person commands — read a linked person, set its locale, erase it."""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import app_context, covers, emit_result, seg

app = typer.Typer()


@app.command("get-person")
@covers(("GET", "/api/conversations/persons/{person_id}"))
def get_person(
    ctx: typer.Context,
    person_id: Annotated[str, typer.Argument(help="Person id (uuid4).")],
) -> None:
    """Read a person — its identity, folded addresses and stored ``locale``.

    ``locale`` is the BCP 47 tag of the person's stored language, or ``null`` when none is
    stored. The person is read as the caller's routes show it: only its addresses on the routes the
    caller reads, each address's ``routes`` cut to those. A person none of whose routes the caller
    reads is a 404, as an unknown one is.

    Example: ``tai conversations get-person 4f1c0e2a-...``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversations/persons/{seg(person_id)}")
    emit_result(ctx_obj, data)


@app.command("set-person-locale")
@covers(("PUT", "/api/conversations/persons/{person_id}/locale"))
def set_person_locale(
    ctx: typer.Context,
    person_id: Annotated[str, typer.Argument(help="Person id (uuid4).")],
    locale: Annotated[
        str | None,
        typer.Argument(help="BCP 47 tag (e.g. he-IL); omit to CLEAR the stored locale."),
    ] = None,
) -> None:
    """Set (or clear) a person's stored ``locale``.

    A conversation's languages are the one its run last stated, the person's stored one, the message's
    own, then the route's; each fixed reply takes the first it has a text for. The value
    set replaces the one the channel seeded; omit ``locale`` to clear it. The same write grant that
    forgets a thread sets a person's locale.

    Example: ``tai conversations set-person-locale 4f1c0e2a-... he-IL``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/conversations/persons/{seg(person_id)}/locale", json={"locale": locale})
    emit_result(ctx_obj, data)


@app.command("delete-person")
@covers(("DELETE", "/api/conversations/persons/{person_id}"))
def delete_person(
    ctx: typer.Context,
    person_id: Annotated[str, typer.Argument(help="Person id (uuid4).")],
) -> None:
    """Erase a linked person ENTIRELY — its aggregated thread, its person row and every address index.

    The aggregated ``bridge:@person:<id>`` thread carries the agent checkpoint, answer records,
    thread indexes, mode override and stated language across every route it spans; the person row
    and every address→person index mapping are dropped too. Every person it absorbed by a link is cleared
    with it: that person's aggregated thread, and every thread on any route that only this person
    and the persons it absorbed wrote in. A thread another person also wrote in is left to them.
    The answer's ``absorbed_person_ids`` lists the absorbed ids it cleared, so their run traces
    can be deleted. On a route whose agent target opens a session per address, each such thread's
    session is closed first, as ``tai session close`` does: only the session's owner may (404
    otherwise), and a session whose turn runs or waits or whose work is open is refused (409, naming
    the session: stop its turn or close it with ``tai session close --force``, then retry).
    Idempotent: erasing an already-gone person is not an error (``erased: false``), and its
    aggregated checkpoint is forgotten regardless. An id a link absorbed into another person is
    refused (409, naming that person in ``absorbed_into_person_id``: erase that one). A turn in
    flight on a thread the erase clears is refused (409, retry once it drains), and so is a write
    by the person that lands in a thread the erase had not reached, in its last moment (409: the
    erase stays marked, and a retry finishes it and clears that thread too). The same write grant
    that forgets a thread erases a person.

    Example: ``tai conversations delete-person 4f1c0e2a-...``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/conversations/persons/{seg(person_id)}")
    emit_result(ctx_obj, data)
