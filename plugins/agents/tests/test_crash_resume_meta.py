"""The ``crash_resume`` setting reaches the agent binding as registration meta.

The durable-session agent DECLARES its ``crash_resume`` setting to the skeleton at registration
as ``meta={"tai42/crash_resume": <setting>}`` on the run tool, threaded through the generic
``agents.agent(name, tags=..., meta=...)`` passthrough. Importing the agent module runs its
``@tai42_app.agents.agent(...)`` decorator through the recording app bound in ``conftest``,
which records the declared meta by name — so this asserts the exact key/shape the skeleton's
run-dispatch seam reads (``tai42/crash_resume``) carries the live setting value.
"""

from __future__ import annotations

from tai42_agents.langchain_deep_agent import agent as _deep_agent  # noqa: F401
from tai42_agents.langchain_deep_agent.settings import langchain_deep_agent_settings

from .conftest import APP

# The platform-generic registration meta key the skeleton run-dispatch seam reads (a
# ``tai42/``-prefixed platform meta key); the agents plugin cannot import the skeleton to share the constant.
_CRASH_RESUME_META_KEY = "tai42/crash_resume"


def test_crash_resume_setting_reaches_the_binding_as_meta() -> None:
    # The recorded meta carries the generic key with the live setting value (beside the pause declaration).
    setting = langchain_deep_agent_settings().crash_resume
    assert APP.agents.meta["langchain_deep_agent"][_CRASH_RESUME_META_KEY] == setting
