"""The ambient state context as the kit and the execution backends below the skeleton see it.

The carrier lives in the contract (:mod:`tai42_contract.states.context`), so a run's door can be read there; a backend
worker firing a scheduled job wraps the tool run in :func:`state_context` here, and the skeleton's write chokepoint
reads it back through :func:`current_state_context`.
"""

from __future__ import annotations

from tai42_contract.states.context import current_state_context, state_context

__all__ = ["current_state_context", "state_context"]
