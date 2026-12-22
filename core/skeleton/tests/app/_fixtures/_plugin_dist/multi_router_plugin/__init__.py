"""A fixture distribution shipping TWO route modules under DISTINCT mount bindings.

Models the accounts-postgres shape: ``routes_login`` (base ``login``) and
``routes_users`` (base ``auth``) live in ONE distribution but bind separately, and
each captures its mount at import (via ``register_route``, which raises off a
binding). Each module imports under ITS OWN binding only, by its own router entry.
"""
