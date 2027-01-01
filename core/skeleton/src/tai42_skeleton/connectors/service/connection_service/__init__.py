"""Connection lifecycle — connect, reconnect, their completion, sub-services, settings, sharing, disconnect, ending.

Single-namespace: a connection is keyed by its uuid4 ``connection_id`` alone
(globally unique). Every record read-modify-write runs under
``connection_lock`` so concurrent writers serialise on a lock-on-write basis.
The lock is best-effort (a Redis outage lets the body run unlocked), so each
read-modify-write additionally persists via compare-and-set on the ciphertext
it loaded: a writer that lost the race raises
:class:`~tai42_skeleton.connectors.service.connection_service.persist.ConcurrentConnectionUpdateError`
instead of clobbering the peer's record (e.g. a concurrently-rotated refresh token).
"""
