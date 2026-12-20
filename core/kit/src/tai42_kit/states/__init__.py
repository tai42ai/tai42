"""Kit-level state helpers the states service and its stand-ins share.

They are the rules a state's schema document holds (``tai42_kit.states.schema_rules``), the
state-template document and its validated form, with the compile of its program bodies
(``tai42_kit.states.templates``), the stored template ids a state declaration and a template
document name (``tai42_kit.states.template_refs``), and the ``template_jq`` program semantics
(``tai42_kit.states.template_jq``). Importers name the submodule; this package re-exports nothing.
"""
