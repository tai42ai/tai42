"""The plugin-owned Redis store: the chats' records, and each web route's entry gate, entry codes, words and settings.

The store is split by the record family it owns, each submodule reaching Redis
through the shared connection helpers in :mod:`connection`:

* :mod:`connection` — the store's Redis connection (the settings guard is private to
  it) and the record-field primitives every family shares.
* :mod:`registrations` — a session registration is the string key
  ``channel:web:session:{token}`` holding the visitor id the cookie token resolves to
  and the web route identity it was minted on. Only a REGISTERED token is a session:
  an unregistered one resolves to nothing, so an invented or planted cookie value can
  never become a conversation address; and the identity is what binds one session to
  one route — a door refuses a session minted elsewhere exactly as it refuses an
  unknown token. A fresh mint gets only ``session_pending_ttl_seconds``;
  ``resolve_session`` reads it and promotes it to the full ``session_ttl_seconds`` of
  the chat it was minted on, so a cookie that comes back never ages out mid-conversation
  while a mint nobody returns with expires in minutes.
* :mod:`route_records` — how one record per web route is held: the string key of its kind's
  prefix and the route's identity, read, replaced, cleared and listed.
* :mod:`chat_settings` — one web chat's own settings, the string key
  ``channel:web:settings:{identity}``; a member it leaves unset has the installation's value.
* :mod:`entry_gate` — the route entry gate: the explicit gate flag, the hashed
  multi-use entry codes, and the per-client guess throttle. A route with no flag is
  ungated, so clearing the store opens every gated page.
* :mod:`words` — a route's own words, the string key ``channel:web:words:{identity}``;
  a route with none is drawn in the built-in ones.
* :mod:`transcript` — the browser-replay transcript, one Redis STREAM per
  conversation keyed by the pair ``(identity, address)``. Each entry holds one
  ready-to-emit SSE frame: an ``event`` name and a ``data`` field already
  ``json.dumps``'d at write, so replay re-emits it verbatim (the JSON encoding is what
  stops a newline in a message body from injecting extra frames). XADD trims to
  exactly the chat's ``transcript_max_entries`` and every append refreshes the key's TTL (one
  pipeline) — the durable record of a turn is the conversation bridge's; this stream
  is a bounded replay buffer only. ``transcript_order`` is the write-order gate: the
  message door holds a conversation's lock from ``accept`` until the visitor's own
  frame is written, and every agent-side append takes it, so a reply the accepted turn
  spawns can never precede the message that caused it.
* :mod:`questions` — a pending-question record, the plugin's hold per delivered
  question: the string key ``channel:web:question:{id}`` holding the delivery's
  ``callback_url`` (``None`` for an ``external`` question, never answered here) plus
  the ``(identity, address)`` the question's end frame is later appended to.
  ``reserve_question`` writes it with a TTL of the remaining answer budget (an expired
  question cannot be answered); ``peek_question`` reads it without claiming (the
  answer door checks ownership first); ``claim_question`` claims it with ``GETDEL``
  for the answer door (atomic — a duplicate answer POST gets ``None``);
  ``watch_question`` and ``queue_question_claim`` read and remove it inside a
  caller's WATCH/MULTI transaction. Beside it, the end mark
  ``channel:web:question-end:{id}``, living to the question's deadline, holds the end
  the platform's settle left.
* :mod:`settlement` — a question's end meeting its record. The settle writes the end
  mark, then reads the record, and claims it and appends its ``chat.settled`` frame in
  one WATCH/MULTI transaction under the pair's ``transcript_order``, so a fault leaves
  the record for a retry and a claim the answer door takes first leaves nothing to
  settle. ``restore_question`` puts a lost claim's record back with ``SET NX``, then
  reads the end mark and settles the card with an end it finds; a record standing under
  the id counts as put back where it is this restore's own write, and raises where it is
  another.
* :mod:`forms` — an ask-less form's submission record, the string key
  ``channel:web:form:{token}`` holding the transcript pair its card was appended to,
  the form's answer schema, and the prompt message. Unlike a question record it is
  READ, never claimed: a form may be submitted again and again (each submission is its
  own participant message), and its TTL is the chat's transcript TTL — the card ages out of
  the replay buffer and its answerability with it.
* :mod:`working` — the live working-on-it frame, one Redis STREAM per conversation
  ``channel:web:working:{identity}:{address}`` holding only the latest ``chat.working``
  frame (XADD trims to exactly one entry and sets the key to expire one frame lifetime
  later, one pipeline). It never enters the transcript; the SSE tail reads it beside
  the transcript so a page that connects reads the current state.
"""
