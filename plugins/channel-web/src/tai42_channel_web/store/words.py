"""The per-identity words store: one record per web route, beside the route's entry gate."""

from __future__ import annotations

from tai42_channel_web.store.route_records import RouteRecords
from tai42_channel_web.words import WebWords, stored_payload


class WordsRecordError(Exception):
    """A stored words record does not parse as :class:`~tai42_channel_web.words.WebWords`.

    Only the words doors and the backup importer write the record, both through the model, so a
    record that fails it was written by something else; it is refused loudly, never drawn as
    the built-in words.
    """


_WORDS = RouteRecords(
    noun="words", prefix="channel:web:words:", model=WebWords, payload=stored_payload, error=WordsRecordError
)

get_words = _WORDS.get
set_words = _WORDS.set
clear_words = _WORDS.clear
list_words = _WORDS.list
