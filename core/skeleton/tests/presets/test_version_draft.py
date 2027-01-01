"""What a new version's body holds: each field sent, and the active version's value of each one left out."""

from __future__ import annotations

from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetBody
from tai42_contract.states.binding import StateBinding

from tai42_skeleton.presets.version_draft import VersionDraft

_ACTIVE = PresetBody(
    base_tool="weather",
    description="active",
    fixed_kwargs={"units": "metric"},
    extensions=[["exta"]],
    output_schema={"type": "object"},
    input_schema={"type": "object", "properties": {}},
    input_map=".in",
    output_map=".out",
    state_binding=StateBinding.model_validate({"states": [{"state": "status", "subject_expr": {"content": ".x"}}]}),
    conversions=[ConversionLine(from_format="application/pdf", to_format="text/plain")],
)


def _over(draft: VersionDraft) -> PresetBody:
    return PresetBody.model_validate(draft.fields_over(_ACTIVE))


def test_every_field_left_out_is_the_active_version_s() -> None:
    assert set(VersionDraft().fields_over(_ACTIVE)) == set(PresetBody.model_fields)
    assert _over(VersionDraft()) == _ACTIVE


def test_a_field_s_empty_value_clears_it() -> None:
    cleared = VersionDraft(
        fixed_kwargs={},
        extensions=[],
        output_schema=None,
        input_schema=None,
        input_map=None,
        output_map=None,
        state_binding=None,
        conversions=[],
    )
    assert _over(cleared) == PresetBody(base_tool="weather", description="active")


def test_a_field_sent_replaces_the_active_one_alone() -> None:
    sent = VersionDraft(description="new", extensions=[["extb"]], input_map=".new")
    assert _over(sent) == _ACTIVE.model_copy(
        update={"description": "new", "extensions": [["extb"]], "input_map": ".new"}
    )


def test_conversions_sent_replace_the_active_ones_whole() -> None:
    lines = [ConversionLine(from_format="text/csv", to_format="text/plain")]
    assert _over(VersionDraft(conversions=lines)) == _ACTIVE.model_copy(update={"conversions": lines})


def test_the_save_region_takes_a_binding_only_where_the_draft_sent_one() -> None:
    assert VersionDraft().admitted(_ACTIVE).state_binding is None
    assert VersionDraft(state_binding=_ACTIVE.state_binding).admitted(_ACTIVE) == _ACTIVE
