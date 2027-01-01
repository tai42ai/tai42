"""The holders of names as their referees answer them, and as the acting caller may read them.

Each referee is asked once for every name together (:func:`holders_by_name`). The caller's view shows a
holder the caller may not read — under a feature tag the caller's role may not read, or a record of an
owned kind outside the caller's reach — as a count, never by name (:func:`holders_view`); a refusal
renders that view (:func:`holders_refusal`, :func:`used_by_refusal`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from tai42_contract.tools import ReferenceHolder, ToolDeleteReferee, ToolRenameReferee

from tai42_skeleton.operations.caller_view import CallerView, NamedRecord, WithheldRecords, caller_view, caller_views
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.template.referee_answers import is_holder_list, referee_name

_ByNameReferee = ToolRenameReferee | ToolDeleteReferee


def _checked_by_name(referee: object, answer: object, asked: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """``answer`` when it maps asked names to lists of ``ReferenceHolder``; any other answer is the referee's bug."""
    if not isinstance(answer, dict) or not all(
        key in asked and is_holder_list(holders) for key, holders in answer.items()
    ):
        raise TypeError(
            f"referee {referee_name(referee)} answered {answer!r} for {sorted(asked)!r}; a referee answers "
            "a dict from asked names to lists of ReferenceHolder"
        )
    return answer


async def _asked_once(
    referees: Sequence[_ByNameReferee], names: Sequence[str]
) -> list[dict[str, list[ReferenceHolder]]]:
    """Each referee's answer for all of ``names`` together, one ask per referee, in registration order."""
    asked = frozenset(names)
    return [_checked_by_name(referee, await referee(asked), asked) for referee in referees]


def _in_order(answers: Sequence[Mapping[str, list[ReferenceHolder]]], names: Sequence[str]) -> list[ReferenceHolder]:
    """Each answer's holders of ``names``, answer by answer, each in ``names``' order."""
    return [holder for answer in answers for name in names for holder in answer.get(name, [])]


async def holders_by_name(referees: Sequence[_ByNameReferee], names: Sequence[str]) -> dict[str, list[ReferenceHolder]]:
    """Every holder ``referees`` answer of each of ``names``, each referee asked once for every name together."""
    answers = await _asked_once(referees, names)
    return {name: _in_order(answers, [name]) for name in names}


def _record_of(holder: ReferenceHolder) -> NamedRecord:
    return NamedRecord(kind=holder.kind, tag=holder.tag, name=holder.name, owned_kind=holder.owned_kind)


def _count_holder(withheld: WithheldRecords) -> ReferenceHolder:
    """The holder standing for the withheld ones of a kind; it names nothing: its ``name`` is the tag."""
    return ReferenceHolder(
        kind=withheld.kind,
        tag=withheld.tag,
        name=withheld.tag,
        locator={"count": withheld.count},
        summary=f"{withheld.kind}: {withheld.text}",
    )


async def holders_view(holders: Sequence[ReferenceHolder]) -> CallerView[ReferenceHolder]:
    """``holders`` as the acting caller may read them: those outside its reach are one count holder per kind."""
    return await caller_view(holders, record_of=_record_of, count_row=_count_holder)


async def holders_refusal(head: str, holders: Sequence[ReferenceHolder], tail: str) -> ConflictError:
    """The 409 a gate raises over the caller's view of ``holders``: ``head``, one line per holder, then what to do.

    ``tail`` is what clears the refusal (``"remove those references first"``). When every
    holder is withheld from the caller, it reads who can do that; when some are, it reads that
    the others need someone with access to their tags, or their owners. The view's holders ride
    in ``extra``.
    """
    view = await holders_view(holders)
    lines = "\n".join(f"- {holder.summary}" for holder in view.rows)
    return ConflictError(
        f"{head} — held by:\n{lines}\n{view.clearing(tail)}",
        extra={"holders": [holder.model_dump() for holder in view.rows]},
    )


async def used_by_refusal(used: Sequence[tuple[str, Sequence[ReferenceHolder]]]) -> ConflictError:
    """The 409 of a write that would take away things still used: each ``(thing, holders)`` of ``used``, in order.

    Each thing is told as ``<thing> is used by:`` and one line per holder, as the caller may read them; the
    caller's view of them all rides in ``extra``.
    """
    every = [holder for _thing, holders in used for holder in holders]
    view, *views = await caller_views(
        [every, *(holders for _thing, holders in used)], record_of=_record_of, count_row=_count_holder
    )
    told = [
        "\n".join([f"{thing} is used by:", *(f"- {holder.summary}" for holder in of_thing.rows)])
        for (thing, _holders), of_thing in zip(used, views, strict=True)
    ]
    return ConflictError("\n".join(told), extra={"holders": [holder.model_dump() for holder in view.rows]})
