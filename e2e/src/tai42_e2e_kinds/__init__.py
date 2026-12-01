"""The e2e suite's fake agent kinds: one plugin of ``agent-kind`` items, each item's module registering its kind.

``fake_kind`` declares one credential setting and ships no connector; ``signin_kind`` ships a
connector named as its sign-in and a fall-back setting. ``doubled_kind`` and ``unshipped_kind``
are declarations a registration refuses, each loaded by a stack that proves the boot aborts.
"""
