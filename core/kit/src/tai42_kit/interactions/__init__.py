"""Kit-level interaction helpers a plugin, a backend, or the skeleton share.

The door-contract evaluator lives here (not in the skeleton) so a backend plugin and the
skeleton's own doors reach it identically — kit is the only package both may import.
"""

from tai42_kit.interactions.callback_pin import CallbackPinReason, CallbackUrlRefusedError, pin_callback_url
from tai42_kit.interactions.door_contract import (
    DOOR_START_DEFAULT,
    DoorContractOutcome,
    evaluate_door_contract,
    parked_entries_for_jq,
)
from tai42_kit.interactions.form_vocabulary import (
    DATE_CONSTRAINT_KEYS,
    FORM_WEEKDAYS,
    FORMAT_PATTERNS,
    RADIO_OPTION_THRESHOLD,
    TIME_OF_KEY,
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
)
from tai42_kit.interactions.media_caps import (
    MediaIngestCapSettings,
    media_ingest_cap_settings,
)
from tai42_kit.interactions.offered_choices import find_option, offered_picks
from tai42_kit.interactions.park_drivers import ParkKillNotReadyError, ParkKillOwnerMissingError

__all__ = [
    "DATE_CONSTRAINT_KEYS",
    "DOOR_START_DEFAULT",
    "FORMAT_PATTERNS",
    "FORM_WEEKDAYS",
    "RADIO_OPTION_THRESHOLD",
    "TIME_OF_KEY",
    "VISIBLE_WHEN_OPS",
    "CallbackPinReason",
    "CallbackUrlRefusedError",
    "DoorContractOutcome",
    "MediaIngestCapSettings",
    "ParkKillNotReadyError",
    "ParkKillOwnerMissingError",
    "display_blocks_of",
    "display_slot_text",
    "drawing_order",
    "drawn_number_bounds",
    "element_drawing_order",
    "evaluate_door_contract",
    "evaluate_visible_when",
    "field_names_of",
    "find_option",
    "hidden_fields",
    "media_ingest_cap_settings",
    "offered_picks",
    "parked_entries_for_jq",
    "pin_callback_url",
    "range_end_floors",
]
