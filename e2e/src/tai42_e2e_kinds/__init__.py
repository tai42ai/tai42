"""The e2e suite's fake plugin: its ``agent-kind`` items, each item's module registering its kind, and a channel item.

``fake_kind`` declares one credential setting and ships no connector; ``signin_kind`` ships a
connector named as its sign-in and a fall-back setting. ``external_channel`` ships a connector connected on
the item's own page or by a form.
"""
