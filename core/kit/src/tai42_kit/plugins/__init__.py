"""Plugin-spec I/O and the stand-in app a plugin's tests import a plugin under.

Every installable TAI plugin ships a ``tai-plugin.yml`` — at its repo root and
as package-data inside the built wheel. The schema is
:class:`tai42_contract.plugins.PluginSpec`; this package does the YAML reading the
pure contract cannot (the contract has no YAML dependency) and validates loudly. Its modules:

- :mod:`tai42_kit.plugins.spec` — the hardened spec loader (:func:`parse_plugin_spec`
  and the file/wheel loaders routed through it).
- :mod:`tai42_kit.plugins.docs` — reading and validating the ``docs/`` tree.
- :mod:`tai42_kit.plugins.env_requirements` — the env vars a spec requires at install.
- :mod:`tai42_kit.plugins.value_homes` — one key, one home: a connector field or a setting.
- :mod:`tai42_kit.plugins.testing` — a recording stand-in app a plugin's tests import it under.
"""

from __future__ import annotations

from tai42_kit.plugins.docs import (
    MAX_DOCS_FILE_BYTES,
    MAX_DOCS_TOTAL_BYTES,
    MDX_SAFE_COMPONENTS,
    PLUGIN_DOCS_DIRNAME,
    PLUGIN_DOCS_INDEX,
    PluginDocsError,
    read_dir_docs,
    read_wheel_docs,
    validate_docs,
)
from tai42_kit.plugins.env_requirements import (
    EnvRequirement,
    accepts_env,
    item_marker_refs,
    required_env,
    required_env_for_spec,
)
from tai42_kit.plugins.spec import (
    MAX_PLUGIN_SPEC_BYTES,
    PLUGIN_SPEC_FILENAME,
    PluginSpecLoadError,
    load_plugin_spec,
    parse_plugin_spec,
    read_wheel_plugin_spec,
)
from tai42_kit.plugins.value_homes import value_home_refusal, value_home_refusals

__all__ = [
    "MAX_DOCS_FILE_BYTES",
    "MAX_DOCS_TOTAL_BYTES",
    "MAX_PLUGIN_SPEC_BYTES",
    "MDX_SAFE_COMPONENTS",
    "PLUGIN_DOCS_DIRNAME",
    "PLUGIN_DOCS_INDEX",
    "PLUGIN_SPEC_FILENAME",
    "EnvRequirement",
    "PluginDocsError",
    "PluginSpecLoadError",
    "accepts_env",
    "item_marker_refs",
    "load_plugin_spec",
    "parse_plugin_spec",
    "read_dir_docs",
    "read_wheel_docs",
    "read_wheel_plugin_spec",
    "required_env",
    "required_env_for_spec",
    "validate_docs",
    "value_home_refusal",
    "value_home_refusals",
]
