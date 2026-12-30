"""The cases of the kit's acts on who waits for a step, on the step a run waits for and on the beginning of a step's
drive, run again on a real Redis.

The park index's writes are Lua scripts, and the in-process Redis runs another Lua than the server. Selected by the
``integration`` marker and run by the kit's integration leg, which names the server in ``TAI42_KIT_REAL_REDIS_URL``;
a run of this set with the URL unset fails, never skips.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from tai42_kit.clients.settings import RedisConnectionSettings

from ..env_gated_tiers import require_real_redis  # noqa: TID252 shared across the suite's packages
from .test_park_abort import (
    test_a_run_another_still_waits_on_goes_on_and_tells_that_one_alone,
    test_a_run_driven_as_nobody_is_left_waiting_on_it_is_asked_to_stop_and_ends,
    test_a_run_parked_on_a_call_alone_ends_with_nothing_of_the_platforms_to_revoke,
    test_a_run_started_at_its_own_door_goes_on_for_that_door,
    test_a_run_the_aborted_step_alone_waited_on_ends_with_its_question,
    test_a_run_whose_end_is_recorded_is_left_as_it_ended,
    test_a_run_whose_waiters_all_died_another_way_ends_at_the_last_ones_death,
    test_a_waiter_is_taken_off_its_pointer_standing_and_the_write_says_how_many_are_left,
    test_a_waiter_that_died_another_way_leaves_the_list_and_the_abort_of_the_last_live_one_ends_the_run,
    test_a_waiter_written_between_two_aborts_keeps_the_run,
    test_each_run_ended_so_leaves_those_it_waited_on_down_to_the_last,
    test_runs_that_wait_on_each_other_in_a_circle_are_each_ended_once,
    test_the_runs_ended_so_stop_at_the_first_another_still_waits_on,
    test_two_aborts_at_once_that_take_the_last_two_waiters_end_the_run_once,
)
from .test_park_abort_driven import (
    test_a_process_that_dies_between_the_removal_and_the_end_leaves_an_abort_that_ends_the_run,
    test_a_run_asking_of_its_own_that_parks_again_is_ended_by_the_redelivered_kill_of_its_question,
    test_a_run_on_calls_alone_that_is_driven_as_its_last_waiter_is_aborted_ends_by_the_redelivered_abort,
    test_a_run_on_calls_alone_that_parks_again_with_no_waiter_left_ends_by_the_redelivered_abort,
    test_a_step_aborted_while_driven_whose_run_parks_again_ends_the_new_step_and_tells_its_waiter,
    test_the_step_a_run_stands_on_is_read_through_each_re_park,
)
from .test_park_index import (
    test_a_different_answer_to_an_answered_member_is_refused_and_its_giver_never_waits,
    test_a_drive_begins_once_and_the_next_one_is_told_when,
    test_a_drive_that_lost_its_lease_or_its_step_begins_nothing,
    test_a_step_whose_drive_began_is_finalized,
)
from .test_park_other_steps import index, test_a_step_parked_over_one_whose_drive_began_has_not_begun
from .test_park_wait import (
    one,
    platform,
    test_a_call_one_waiter_went_on_without_owes_its_end_to_the_one_told,
    test_a_field_written_as_a_step_is_ended_from_outside_refuses_the_end,
    test_a_fire_that_raises_is_fired_again_and_those_served_before_it_are_not,
    test_a_give_up_on_a_live_step_ends_it_by_its_driver_then_delivers,
    test_a_give_up_on_a_resolved_step_delivers_its_recorded_end,
    test_a_kill_ends_the_step_and_every_waiters_step_across_drivers,
    test_a_kill_of_a_driven_step_raises_and_lands_after,
    test_a_kill_of_a_key_nobody_holds_raises_where_one_must_hold_it,
    test_a_kill_of_a_resolved_step_kills_the_waiters_its_end_did_not_reach_and_drops_it,
    test_a_kill_of_a_resolved_step_tells_a_waiter_of_another_run_its_recorded_end_and_drops_it,
    test_a_kill_of_an_aborted_step_keeps_its_record,
    test_a_kill_tells_a_waiter_of_another_run_which_goes_on_and_ends_the_killed_runs_own,
    test_a_kill_whose_waiter_has_not_parked_raises_and_the_next_one_tells_it,
    test_a_later_deadline_grows_each_waiter_and_theirs_and_an_earlier_one_grows_nothing,
    test_a_note_of_what_is_delivered_on_a_record_that_is_gone_raises_and_writes_nothing,
    test_a_re_park_keeps_the_steps_waiters_and_its_record_lists_none,
    test_a_receiver_its_end_never_reached_is_fired_by_what_its_key_says,
    test_a_receiver_reads_the_end_while_a_waiter_not_parked_yet_is_left_owed_to_the_platform,
    test_a_receiver_that_is_no_waiter_reads_the_end_of_the_call_it_answered,
    test_a_released_waiter_is_served_untold_and_the_end_is_the_runs_own_under_its_key,
    test_a_served_mark_on_a_record_that_is_gone_raises,
    test_a_step_nobody_waits_for_inline_is_driven_under_the_declaration_its_holder_stood_under,
    test_a_step_with_no_waiter_hands_back_its_own_end,
    test_a_waiter_bound_now_is_the_run_of_the_innermost_routing,
    test_a_waiter_not_parked_yet_raises_and_the_next_attempt_delivers,
    test_a_waiter_takes_the_deadline_of_the_step_it_waits_for_as_it_parks,
    test_a_waiter_that_drives_now_turns_the_fire_away_and_the_next_delivery_lands,
    test_a_waiter_that_waits_inline_reads_the_end_and_is_neither_fired_nor_marked,
    test_a_waiter_whose_identity_is_refused_ends_failed_at_once_and_is_never_told_again,
    test_a_waiters_growth_stops_at_its_drivers_bound,
    test_a_waiters_wait_is_reported_once,
    test_an_abort_of_a_step_alone_tells_every_waiter_whatever_its_run,
    test_an_aborted_end_reaches_its_waiters_as_failed,
    test_an_answer_adds_its_waiter_in_its_own_write_and_once_per_key,
    test_an_answer_is_taken_where_the_step_waits_for_no_run_its_giver_is_nested_in,
    test_an_answer_of_a_run_the_step_waits_for_is_refused_and_writes_nothing,
    test_an_answerer_refused_for_another_answer_given_before_keeps_a_door_only_where_it_waits_already,
    test_an_answerer_refused_for_the_circle_it_would_close_leaves_no_door,
    test_an_end_a_receiver_took_is_not_delivered_again_where_a_late_waiter_went_on_without_it,
    test_an_end_reaches_its_waiter_once_and_a_second_delivery_fires_nothing,
    test_an_index_with_no_redis_holds_nothing_and_is_never_read,
    test_at_the_bound_a_waiter_that_cannot_be_told_fails_under_its_own_key_where_it_was_released,
    test_at_the_bound_a_waiter_that_cannot_be_told_tells_its_own_waiter_which_ends,
    test_at_the_bound_a_waiter_that_never_parked_fails_under_its_key_and_nothing_is_ended,
    test_before_the_bound_a_give_up_whose_fire_raises_lets_the_raise_go,
    test_of_two_waiters_one_nested_in_the_other_the_outermosts_wait_alone_is_reported,
    test_the_door_and_the_declaration_of_a_waiter_are_those_its_run_made_its_dispatch_under,
    test_the_end_of_each_waiter_goes_to_its_own_door,
    test_the_failure_of_a_waiter_whose_identity_is_refused_is_told_the_run_that_waits_for_it,
    test_the_replay_of_a_re_park_makes_up_a_growth_that_was_lost,
    test_two_runs_that_wait_on_each_others_calls_are_each_told_once,
    test_what_a_driver_notes_on_an_end_reaches_the_runs_of_that_driver_alone,
    two,
)
from .test_park_waited import (
    test_a_followed_deadline_stops_at_the_waiting_drivers_bound,
    test_a_park_on_a_call_whose_step_is_gone_keeps_the_deadline_it_was_given,
    test_a_park_reads_the_deadline_of_the_step_it_waits_for_in_another_index,
    test_a_pointer_lives_as_long_as_its_steps_barrier,
    test_a_step_that_parked_again_before_its_waiters_park_is_followed_by_the_waiters_second_read,
    test_a_waiter_that_parks_before_its_step_parks_again_is_grown_by_that_park,
    test_a_waiters_pointer_names_the_step_that_lists_it_until_that_step_ends,
    test_calls_that_wait_on_each_other_are_walked_once,
    test_the_end_of_a_step_leaves_a_pointer_that_names_another,
    test_the_open_questions_behind_a_chained_call_are_named_through_two_indexes_with_their_latest_deadline,
)

pytestmark = pytest.mark.integration

__all__ = [
    "index",
    "one",
    "platform",
    "test_a_call_one_waiter_went_on_without_owes_its_end_to_the_one_told",
    "test_a_different_answer_to_an_answered_member_is_refused_and_its_giver_never_waits",
    "test_a_drive_begins_once_and_the_next_one_is_told_when",
    "test_a_drive_that_lost_its_lease_or_its_step_begins_nothing",
    "test_a_field_written_as_a_step_is_ended_from_outside_refuses_the_end",
    "test_a_fire_that_raises_is_fired_again_and_those_served_before_it_are_not",
    "test_a_followed_deadline_stops_at_the_waiting_drivers_bound",
    "test_a_give_up_on_a_live_step_ends_it_by_its_driver_then_delivers",
    "test_a_give_up_on_a_resolved_step_delivers_its_recorded_end",
    "test_a_kill_ends_the_step_and_every_waiters_step_across_drivers",
    "test_a_kill_of_a_driven_step_raises_and_lands_after",
    "test_a_kill_of_a_key_nobody_holds_raises_where_one_must_hold_it",
    "test_a_kill_of_a_resolved_step_kills_the_waiters_its_end_did_not_reach_and_drops_it",
    "test_a_kill_of_a_resolved_step_tells_a_waiter_of_another_run_its_recorded_end_and_drops_it",
    "test_a_kill_of_an_aborted_step_keeps_its_record",
    "test_a_kill_tells_a_waiter_of_another_run_which_goes_on_and_ends_the_killed_runs_own",
    "test_a_kill_whose_waiter_has_not_parked_raises_and_the_next_one_tells_it",
    "test_a_later_deadline_grows_each_waiter_and_theirs_and_an_earlier_one_grows_nothing",
    "test_a_note_of_what_is_delivered_on_a_record_that_is_gone_raises_and_writes_nothing",
    "test_a_park_on_a_call_whose_step_is_gone_keeps_the_deadline_it_was_given",
    "test_a_park_reads_the_deadline_of_the_step_it_waits_for_in_another_index",
    "test_a_pointer_lives_as_long_as_its_steps_barrier",
    "test_a_process_that_dies_between_the_removal_and_the_end_leaves_an_abort_that_ends_the_run",
    "test_a_re_park_keeps_the_steps_waiters_and_its_record_lists_none",
    "test_a_receiver_its_end_never_reached_is_fired_by_what_its_key_says",
    "test_a_receiver_reads_the_end_while_a_waiter_not_parked_yet_is_left_owed_to_the_platform",
    "test_a_receiver_that_is_no_waiter_reads_the_end_of_the_call_it_answered",
    "test_a_released_waiter_is_served_untold_and_the_end_is_the_runs_own_under_its_key",
    "test_a_run_another_still_waits_on_goes_on_and_tells_that_one_alone",
    "test_a_run_asking_of_its_own_that_parks_again_is_ended_by_the_redelivered_kill_of_its_question",
    "test_a_run_driven_as_nobody_is_left_waiting_on_it_is_asked_to_stop_and_ends",
    "test_a_run_on_calls_alone_that_is_driven_as_its_last_waiter_is_aborted_ends_by_the_redelivered_abort",
    "test_a_run_on_calls_alone_that_parks_again_with_no_waiter_left_ends_by_the_redelivered_abort",
    "test_a_run_parked_on_a_call_alone_ends_with_nothing_of_the_platforms_to_revoke",
    "test_a_run_started_at_its_own_door_goes_on_for_that_door",
    "test_a_run_the_aborted_step_alone_waited_on_ends_with_its_question",
    "test_a_run_whose_end_is_recorded_is_left_as_it_ended",
    "test_a_run_whose_waiters_all_died_another_way_ends_at_the_last_ones_death",
    "test_a_served_mark_on_a_record_that_is_gone_raises",
    "test_a_step_aborted_while_driven_whose_run_parks_again_ends_the_new_step_and_tells_its_waiter",
    "test_a_step_nobody_waits_for_inline_is_driven_under_the_declaration_its_holder_stood_under",
    "test_a_step_parked_over_one_whose_drive_began_has_not_begun",
    "test_a_step_that_parked_again_before_its_waiters_park_is_followed_by_the_waiters_second_read",
    "test_a_step_whose_drive_began_is_finalized",
    "test_a_step_with_no_waiter_hands_back_its_own_end",
    "test_a_waiter_bound_now_is_the_run_of_the_innermost_routing",
    "test_a_waiter_is_taken_off_its_pointer_standing_and_the_write_says_how_many_are_left",
    "test_a_waiter_not_parked_yet_raises_and_the_next_attempt_delivers",
    "test_a_waiter_takes_the_deadline_of_the_step_it_waits_for_as_it_parks",
    "test_a_waiter_that_died_another_way_leaves_the_list_and_the_abort_of_the_last_live_one_ends_the_run",
    "test_a_waiter_that_drives_now_turns_the_fire_away_and_the_next_delivery_lands",
    "test_a_waiter_that_parks_before_its_step_parks_again_is_grown_by_that_park",
    "test_a_waiter_that_waits_inline_reads_the_end_and_is_neither_fired_nor_marked",
    "test_a_waiter_whose_identity_is_refused_ends_failed_at_once_and_is_never_told_again",
    "test_a_waiter_written_between_two_aborts_keeps_the_run",
    "test_a_waiters_growth_stops_at_its_drivers_bound",
    "test_a_waiters_pointer_names_the_step_that_lists_it_until_that_step_ends",
    "test_a_waiters_wait_is_reported_once",
    "test_an_abort_of_a_step_alone_tells_every_waiter_whatever_its_run",
    "test_an_aborted_end_reaches_its_waiters_as_failed",
    "test_an_answer_adds_its_waiter_in_its_own_write_and_once_per_key",
    "test_an_answer_is_taken_where_the_step_waits_for_no_run_its_giver_is_nested_in",
    "test_an_answer_of_a_run_the_step_waits_for_is_refused_and_writes_nothing",
    "test_an_answerer_refused_for_another_answer_given_before_keeps_a_door_only_where_it_waits_already",
    "test_an_answerer_refused_for_the_circle_it_would_close_leaves_no_door",
    "test_an_end_a_receiver_took_is_not_delivered_again_where_a_late_waiter_went_on_without_it",
    "test_an_end_reaches_its_waiter_once_and_a_second_delivery_fires_nothing",
    "test_an_index_with_no_redis_holds_nothing_and_is_never_read",
    "test_at_the_bound_a_waiter_that_cannot_be_told_fails_under_its_own_key_where_it_was_released",
    "test_at_the_bound_a_waiter_that_cannot_be_told_tells_its_own_waiter_which_ends",
    "test_at_the_bound_a_waiter_that_never_parked_fails_under_its_key_and_nothing_is_ended",
    "test_before_the_bound_a_give_up_whose_fire_raises_lets_the_raise_go",
    "test_calls_that_wait_on_each_other_are_walked_once",
    "test_each_run_ended_so_leaves_those_it_waited_on_down_to_the_last",
    "test_of_two_waiters_one_nested_in_the_other_the_outermosts_wait_alone_is_reported",
    "test_runs_that_wait_on_each_other_in_a_circle_are_each_ended_once",
    "test_the_door_and_the_declaration_of_a_waiter_are_those_its_run_made_its_dispatch_under",
    "test_the_end_of_a_step_leaves_a_pointer_that_names_another",
    "test_the_end_of_each_waiter_goes_to_its_own_door",
    "test_the_failure_of_a_waiter_whose_identity_is_refused_is_told_the_run_that_waits_for_it",
    "test_the_open_questions_behind_a_chained_call_are_named_through_two_indexes_with_their_latest_deadline",
    "test_the_replay_of_a_re_park_makes_up_a_growth_that_was_lost",
    "test_the_runs_ended_so_stop_at_the_first_another_still_waits_on",
    "test_the_step_a_run_stands_on_is_read_through_each_re_park",
    "test_two_aborts_at_once_that_take_the_last_two_waiters_end_the_run_once",
    "test_two_runs_that_wait_on_each_others_calls_are_each_told_once",
    "test_what_a_driver_notes_on_an_end_reaches_the_runs_of_that_driver_alone",
    "two",
]


@pytest.fixture
def key_prefix() -> str:
    """The prefix of every key a test writes on the real server."""
    return f"t{uuid.uuid4().hex}"


@pytest.fixture
async def fake_redis(key_prefix: str) -> AsyncIterator[Any]:
    """The real server in place of the in-process one; what a test wrote there is deleted after it."""
    from redis.asyncio import Redis

    client = Redis.from_url(require_real_redis("Lua scripting"), decode_responses=True)
    try:
        yield client
    finally:
        keys = [key async for key in client.scan_iter(f"{key_prefix}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


@pytest.fixture
def make_index(fake_redis: Any, horizon_app: None, key_prefix: str) -> Callable[[str], Any]:
    from tai42_kit.interactions.park_index import ParkIndex

    @contextlib.asynccontextmanager
    async def _client() -> AsyncIterator[Any]:
        yield fake_redis

    def _make(namespace: str) -> ParkIndex:
        return ParkIndex(
            f"{key_prefix}:{namespace}", RedisConnectionSettings(redis_url="redis://unused"), client=_client
        )

    return _make
