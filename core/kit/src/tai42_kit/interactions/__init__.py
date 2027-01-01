"""Kit-level interaction helpers a plugin, a backend, or the skeleton share.

The door-contract evaluator lives here (not in the skeleton) so a backend plugin and the
skeleton's own doors reach it identically — kit is the only package both may import.
"""

from tai42_kit.interactions._park_types import DriveBegunError
from tai42_kit.interactions.callback_pin import CallbackPinReason, CallbackUrlRefusedError, pin_callback_url
from tai42_kit.interactions.door_contract import (
    DOOR_START_DEFAULT,
    DoorContractOutcome,
    evaluate_door_contract,
    parked_entries_for_jq,
)
from tai42_kit.interactions.door_contract_view import door_contract_view
from tai42_kit.interactions.form_entry import EnteredForm, entered_form
from tai42_kit.interactions.form_shown import shown_values
from tai42_kit.interactions.form_times import (
    form_with_times_written,
    options_with_times_written,
    with_times_written,
    written_date_time,
    written_time,
)
from tai42_kit.interactions.form_vocabulary import (
    DATE_CONSTRAINT_KEYS,
    FORM_WEEKDAYS,
    FORMAT_PATTERNS,
    RADIO_OPTION_THRESHOLD,
    TIME_OF_KEY,
    TYPED_TIME_PATTERN,
    VISIBLE_WHEN_OPS,
    display_blocks_of,
    display_slot_text,
    drawing_order,
    drawn_number_bounds,
    element_drawing_order,
    evaluate_visible_when,
    field_names_of,
    hidden_fields,
    range_end_floors,
    resolve_moving_dates,
)
from tai42_kit.interactions.media_ingest_settings import (
    MediaIngestOwn,
    MediaIngestSettings,
    media_ingest_over,
    media_ingest_own_checked,
    media_ingest_settings,
)
from tai42_kit.interactions.offered_choices import choice_name, field_choices, find_option, offered_picks
from tai42_kit.interactions.park_drivers import ParkKillNotReadyError, ParkKillOwnerMissingError

__all__ = [
    "DATE_CONSTRAINT_KEYS",
    "DOOR_START_DEFAULT",
    "FORMAT_PATTERNS",
    "FORM_WEEKDAYS",
    "RADIO_OPTION_THRESHOLD",
    "TIME_OF_KEY",
    "TYPED_TIME_PATTERN",
    "VISIBLE_WHEN_OPS",
    "CallbackPinReason",
    "CallbackUrlRefusedError",
    "DoorContractOutcome",
    "DriveBegunError",
    "EnteredForm",
    "MediaIngestOwn",
    "MediaIngestSettings",
    "ParkKillNotReadyError",
    "ParkKillOwnerMissingError",
    "choice_name",
    "display_blocks_of",
    "display_slot_text",
    "door_contract_view",
    "drawing_order",
    "drawn_number_bounds",
    "element_drawing_order",
    "entered_form",
    "evaluate_door_contract",
    "evaluate_visible_when",
    "field_choices",
    "field_names_of",
    "find_option",
    "form_with_times_written",
    "hidden_fields",
    "media_ingest_over",
    "media_ingest_own_checked",
    "media_ingest_settings",
    "offered_picks",
    "options_with_times_written",
    "parked_entries_for_jq",
    "pin_callback_url",
    "range_end_floors",
    "resolve_moving_dates",
    "shown_values",
    "with_times_written",
    "written_date_time",
    "written_time",
]
