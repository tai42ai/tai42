"""Subject resolution: each reference form's subject, and each refusal's text, once."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states import StateContext, StateSubject, SubjectCandidates
from tai42_contract.states.errors import SubjectRefusedError

from tai42_kit.states.subjects import resolve_subject_reference

_STATE = "probe-state"

_CONTEXT = StateContext(
    door="hook",
    candidates=SubjectCandidates(target_kind="agent", target_name="relay", by_kind={"session": "s-1"}),
    thread="t-1",
)


class _DefaultKind:
    """A ``default_kind`` reader answering ``thread`` and counting its awaits."""

    def __init__(self) -> None:
        self.awaited = 0

    async def __call__(self) -> str:
        self.awaited += 1
        return "thread"


def _subject(kind: str, key: str, *, target_kind: str = "agent", target_name: str = "relay") -> StateSubject:
    return StateSubject.model_validate(
        {"target_kind": target_kind, "target_name": target_name, "kind": kind, "key": key}
    )


async def _resolve(ref: Any, ctx: StateContext | None = _CONTEXT, default_kind: _DefaultKind | None = None) -> Any:
    return await resolve_subject_reference(_STATE, ref, default_kind=default_kind or _DefaultKind(), ctx=ctx)


@pytest.mark.parametrize("ctx", [_CONTEXT, None], ids=["context", "no-context"])
async def test_a_full_mapping_is_the_subject_and_reads_no_default_kind(ctx: StateContext | None) -> None:
    default_kind = _DefaultKind()
    ref = {"target_kind": "tool", "target_name": "probe", "kind": "session", "key": "s-9"}
    resolved = await _resolve(ref, ctx, default_kind)
    assert resolved == _subject("session", "s-9", target_kind="tool", target_name="probe")
    assert default_kind.awaited == 0


async def test_a_kind_key_mapping_takes_its_target_from_the_context_and_reads_no_default_kind() -> None:
    default_kind = _DefaultKind()
    assert await _resolve({"kind": "session", "key": "s-7"}, default_kind=default_kind) == _subject("session", "s-7")
    assert default_kind.awaited == 0


async def test_a_key_string_takes_the_default_kind_and_the_context_target() -> None:
    default_kind = _DefaultKind()
    assert await _resolve("k-9", default_kind=default_kind) == _subject("thread", "k-9")
    assert default_kind.awaited == 1


async def test_none_takes_the_context_s_thread_as_the_thread_kind_candidate() -> None:
    assert await _resolve(None) == _subject("thread", "t-1")


async def test_none_takes_the_candidate_of_the_default_kind() -> None:
    ctx = StateContext(
        door="hook",
        candidates=SubjectCandidates(target_kind="agent", target_name="relay", by_kind={"thread": "t-2"}),
        thread=None,
    )
    assert await _resolve(None, ctx) == _subject("thread", "t-2")


def _half(**target: str) -> dict[str, str]:
    return {**target, "kind": "thread", "key": "k"}


@pytest.mark.parametrize(
    ("ref", "ctx", "message"),
    [
        (
            _half(target_kind="agent"),
            _CONTEXT,
            "state 'probe-state': an explicit subject must give both target_kind and target_name or neither",
        ),
        (
            _half(target_name="relay"),
            _CONTEXT,
            "state 'probe-state': an explicit subject must give both target_kind and target_name or neither",
        ),
        (
            {"kind": "thread", "key": "k"},
            None,
            "state 'probe-state': subject {'kind': 'thread', 'key': 'k'} names no target and no ambient context "
            "is in scope to supply one — give target_kind and target_name",
        ),
        (
            "k",
            None,
            "state 'probe-state': subject 'k' names no target and no ambient context is in scope to supply one "
            "— give target_kind and target_name",
        ),
        (None, None, "state 'probe-state': no subject in scope: pass subject explicitly"),
        (
            {"kind": "thread", "key": "k"},
            StateContext(door="system", candidates=None, thread=None),
            "state 'probe-state': subject {'kind': 'thread', 'key': 'k'} names no target and the ambient 'system' "
            "door resolved no subject to supply one — give target_kind and target_name",
        ),
        (
            "k",
            StateContext(door="system", candidates=None, thread=None),
            "state 'probe-state': subject 'k' names no target and the ambient 'system' door resolved no subject "
            "to supply one — give target_kind and target_name",
        ),
        (
            None,
            StateContext(door="system", candidates=None, thread="t-1"),
            "state 'probe-state': the ambient 'system' door resolved no subject — pass subject explicitly",
        ),
        (
            None,
            StateContext(
                door="schedule",
                candidates=SubjectCandidates(target_kind="agent", target_name="relay", by_kind={"session": "s-1"}),
                thread=None,
            ),
            "state 'probe-state': the ambient 'schedule' door resolved no subject of kind 'thread' "
            "(the state's default_subject_kind) — pass subject explicitly",
        ),
        ("", _CONTEXT, "state 'probe-state': a subject key must be a non-empty string, got ''"),
        ("   ", _CONTEXT, "state 'probe-state': a subject key must be a non-empty string, got '   '"),
        (7, _CONTEXT, "state 'probe-state': a subject is a subject object, a key string or omitted, got 7"),
        (
            ["thread", "k"],
            _CONTEXT,
            "state 'probe-state': a subject is a subject object, a key string or omitted, got ['thread', 'k']",
        ),
    ],
    ids=[
        "target-kind-alone",
        "target-name-alone",
        "kind-key-without-context",
        "key-without-context",
        "none-without-context",
        "kind-key-under-no-candidates",
        "key-under-no-candidates",
        "none-under-no-candidates",
        "missing-candidate",
        "empty-key",
        "blank-key",
        "number",
        "list",
    ],
)
async def test_a_reference_that_cannot_be_resolved_is_refused_with_its_text(
    ref: Any, ctx: StateContext | None, message: str
) -> None:
    with pytest.raises(SubjectRefusedError) as refused:
        await _resolve(ref, ctx)
    assert str(refused.value) == message


async def test_a_foreign_shape_is_refused_without_reading_the_default_kind() -> None:
    default_kind = _DefaultKind()
    with pytest.raises(SubjectRefusedError):
        await _resolve(7, default_kind=default_kind)
    assert default_kind.awaited == 0


@pytest.mark.parametrize(
    ("ref", "field"),
    [
        ({"target_kind": "nowhere", "target_name": "relay", "kind": "thread", "key": "k"}, "target_kind: "),
        ({"target_kind": "agent", "target_name": "relay", "kind": "thread", "key": " "}, "key: "),
        ({"target_kind": "agent", "target_name": "relay", "kind": "thread", "key": "k", "x": 1}, "Extra inputs"),
        ({"kind": "Bad Kind", "key": "k"}, "kind: "),
    ],
)
async def test_a_mapping_that_is_no_valid_subject_is_refused_naming_the_field_not_the_reference(
    ref: Any, field: str
) -> None:
    with pytest.raises(SubjectRefusedError) as refused:
        await _resolve(ref)
    assert str(refused.value).startswith(f"state 'probe-state': the subject is not a valid subject: {field}")
    assert repr(ref) not in str(refused.value)
