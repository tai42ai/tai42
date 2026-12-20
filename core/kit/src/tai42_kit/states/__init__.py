"""Kit-level state helpers the states service and its stand-ins share.

They are the rules a state's schema document holds (``tai42_kit.states.schema_rules``), the walk
of its schema nodes (``tai42_kit.states.schema_walk``), the validation of its record documents
(``tai42_kit.states.record_validation``), whether a new schema narrows the one records were stored under
(``tai42_kit.states.schema_narrowing``), the rules a change of the effective schema meets while records exist
(``tai42_kit.states.schema_change_rules``), the state-template document and its validated form, with
the compile of its program bodies, the rules an attach's values hold and the composition of the
effective schema (``tai42_kit.states.templates``), the stored template ids a state declaration and a template
document name (``tai42_kit.states.template_refs``), the ``template_jq`` program semantics
(``tai42_kit.states.template_jq``), the op apply (``tai42_kit.states.apply``) and subject
resolution (``tai42_kit.states.subjects``). Importers name the submodule; this package
re-exports nothing.
"""
