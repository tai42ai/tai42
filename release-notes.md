:robot: I have created a release *beep* *boop*
---


<details><summary>tai42-accounts-postgres: 15.0.1</summary>

## [15.0.1](https://github.com/tai42ai/tai42/compare/tai42-accounts-postgres-v15.0.0...tai42-accounts-postgres-v15.0.1) (2027-01-02)


### Dependencies

* plugins/accounts-postgres/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/accounts-postgres/pyproject.toml: `tai42-kit[postgres,redis]>=45.0,<46` ’ `tai42-kit[postgres,redis]>=46.0,<47`
* plugins/accounts-postgres/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/accounts-postgres/src/tai42_accounts_postgres/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-agents: 23.0.1</summary>

## [23.0.1](https://github.com/tai42ai/tai42/compare/tai42-agents-v23.0.0...tai42-agents-v23.0.1) (2027-01-02)


### Dependencies

* plugins/agents/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/agents/pyproject.toml: `tai42-kit>=45.0,<46` ’ `tai42-kit>=46.0,<47`
* plugins/agents/pyproject.toml: `tai42-skeleton>=71.0,<72` ’ `tai42-skeleton>=72.0,<73`
* plugins/agents/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/agents/src/tai42_agents/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-backend-arq: 19.0.1</summary>

## [19.0.1](https://github.com/tai42ai/tai42/compare/tai42-backend-arq-v19.0.0...tai42-backend-arq-v19.0.1) (2027-01-02)


### Dependencies

* plugins/backend-arq/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/backend-arq/pyproject.toml: `tai42-kit[jq,redis]>=45.0,<46` ’ `tai42-kit[jq,redis]>=46.0,<47`
* plugins/backend-arq/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/backend-arq/src/tai42_backend_arq/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-backend-celery: 21.0.0</summary>

## [21.0.0](https://github.com/tai42ai/tai42/compare/tai42-backend-celery-v20.0.0...tai42-backend-celery-v21.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))


### Dependencies

* plugins/backend-celery/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/backend-celery/pyproject.toml: `tai42-kit[jq]>=45.0,<46` ’ `tai42-kit[jq]>=46.0,<47`
* plugins/backend-celery/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/backend-celery/src/tai42_backend_celery/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-backend-rq: 19.0.1</summary>

## [19.0.1](https://github.com/tai42ai/tai42/compare/tai42-backend-rq-v19.0.0...tai42-backend-rq-v19.0.1) (2027-01-02)


### Dependencies

* plugins/backend-rq/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/backend-rq/pyproject.toml: `tai42-kit[jq]>=45.0,<46` ’ `tai42-kit[jq]>=46.0,<47`
* plugins/backend-rq/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/backend-rq/src/tai42_backend_rq/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-channel-slack: 22.0.1</summary>

## [22.0.1](https://github.com/tai42ai/tai42/compare/tai42-channel-slack-v22.0.0...tai42-channel-slack-v22.0.1) (2027-01-02)


### Bug Fixes

* keep typed text out of the Slack log, and build the web chat with the Studio SDK ([#1070](https://github.com/tai42ai/tai42/issues/1070)) ([5c4813a](https://github.com/tai42ai/tai42/commit/5c4813a2dbb4f75a67b4f5e6187ee69a3a5d93ef))


### Dependencies

* plugins/channel-slack/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/channel-slack/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/channel-slack/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/channel-slack/src/tai42_channel_slack/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-channel-telegram: 20.0.1</summary>

## [20.0.1](https://github.com/tai42ai/tai42/compare/tai42-channel-telegram-v20.0.0...tai42-channel-telegram-v20.0.1) (2027-01-02)


### Dependencies

* plugins/channel-telegram/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/channel-telegram/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/channel-telegram/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/channel-telegram/src/tai42_channel_telegram/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-channel-twilio: 18.0.1</summary>

## [18.0.1](https://github.com/tai42ai/tai42/compare/tai42-channel-twilio-v18.0.0...tai42-channel-twilio-v18.0.1) (2027-01-02)


### Dependencies

* plugins/channel-twilio/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/channel-twilio/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/channel-twilio/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/channel-twilio/src/tai42_channel_twilio/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-channel-web: 27.0.2</summary>

## [27.0.2](https://github.com/tai42ai/tai42/compare/tai42-channel-web-v27.0.1...tai42-channel-web-v27.0.2) (2027-01-02)


### Bug Fixes

* keep typed text out of the Slack log, and build the web chat with the Studio SDK ([#1070](https://github.com/tai42ai/tai42/issues/1070)) ([5c4813a](https://github.com/tai42ai/tai42/commit/5c4813a2dbb4f75a67b4f5e6187ee69a3a5d93ef))


### Dependencies

* plugins/channel-web/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/channel-web/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/channel-web/pyproject.toml: `tai42-skeleton>=71.0,<72` ’ `tai42-skeleton>=72.0,<73`
* plugins/channel-web/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/channel-web/src/tai42_channel_web/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-channel-whatsapp: 30.0.0</summary>

## [30.0.0](https://github.com/tai42ai/tai42/compare/tai42-channel-whatsapp-v29.0.0...tai42-channel-whatsapp-v30.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))


### Dependencies

* plugins/channel-whatsapp/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/channel-whatsapp/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/channel-whatsapp/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/channel-whatsapp/src/tai42_channel_whatsapp/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-cli: 39.0.0</summary>

## [39.0.0](https://github.com/tai42ai/tai42/compare/tai42-cli-v38.0.0...tai42-cli-v39.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))


### Dependencies

* core/cli/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* core/cli/src/tai42_cli/templates/tool/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* core/cli/src/tai42_cli/templates/tool/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-contract: 48.0.0</summary>

## [48.0.0](https://github.com/tai42ai/tai42/compare/tai42-contract-v47.0.0...tai42-contract-v48.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))
</details>

<details><summary>tai42-e2e: 49.0.0</summary>

## [49.0.0](https://github.com/tai42ai/tai42/compare/tai42-e2e-v48.0.0...tai42-e2e-v49.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))


### Dependencies

* e2e/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* e2e/pyproject.toml: `tai42-kit[llm,anthropic,google,mistral,xai,jq,uvicorn,redis,postgres,curl,monitoring]>=45.0,<46` ’ `tai42-kit[llm,anthropic,google,mistral,xai,jq,uvicorn,redis,postgres,curl,monitoring]>=46.0,<47`
* e2e/pyproject.toml: `tai42-skeleton[toolbox,files]>=71.0,<72` ’ `tai42-skeleton[toolbox,files]>=72.0,<73`
* e2e/pyproject.toml: `tai42-toolbox[http,prometheus,chain,embeddings,proxy,classifier]>=13.0,<14` ’ `tai42-toolbox[http,prometheus,chain,embeddings,proxy,classifier]>=14.0,<15`
* e2e/pyproject.toml: `tai42-backend-celery>=20.0,<21` ’ `tai42-backend-celery>=21.0,<22`
* e2e/pyproject.toml: `tai42-channel-whatsapp>=29.0,<30` ’ `tai42-channel-whatsapp>=30.0,<31`
* e2e/src/tai42_e2e_kinds/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-identity-redis: 9.0.1</summary>

## [9.0.1](https://github.com/tai42ai/tai42/compare/tai42-identity-redis-v9.0.0...tai42-identity-redis-v9.0.1) (2027-01-02)


### Dependencies

* plugins/identity-redis/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/identity-redis/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/identity-redis/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/identity-redis/src/tai42_identity_redis/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-kit: 46.0.0</summary>

## [46.0.0](https://github.com/tai42ai/tai42/compare/tai42-kit-v45.0.0...tai42-kit-v46.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))


### Dependencies

* core/kit/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
</details>

<details><summary>tai42-monitoring-langfuse: 11.0.1</summary>

## [11.0.1](https://github.com/tai42ai/tai42/compare/tai42-monitoring-langfuse-v11.0.0...tai42-monitoring-langfuse-v11.0.1) (2027-01-02)


### Dependencies

* plugins/monitoring-langfuse/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/monitoring-langfuse/pyproject.toml: `tai42-kit[monitoring]>=45.0,<46` ’ `tai42-kit[monitoring]>=46.0,<47`
* plugins/monitoring-langfuse/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/monitoring-langfuse/src/tai42_monitoring_langfuse/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-sandbox-docker: 10.0.1</summary>

## [10.0.1](https://github.com/tai42ai/tai42/compare/tai42-sandbox-docker-v10.0.0...tai42-sandbox-docker-v10.0.1) (2027-01-02)


### Dependencies

* plugins/sandbox-docker/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/sandbox-docker/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/sandbox-docker/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/sandbox-docker/src/tai42_sandbox_docker/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-sandbox-local: 8.0.1</summary>

## [8.0.1](https://github.com/tai42ai/tai42/compare/tai42-sandbox-local-v8.0.0...tai42-sandbox-local-v8.0.1) (2027-01-02)


### Dependencies

* plugins/sandbox-local/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/sandbox-local/pyproject.toml: `tai42-kit[redis]>=45.0,<46` ’ `tai42-kit[redis]>=46.0,<47`
* plugins/sandbox-local/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/sandbox-local/src/tai42_sandbox_local/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-skeleton: 72.0.0</summary>

## [72.0.0](https://github.com/tai42ai/tai42/compare/tai42-skeleton-v71.0.0...tai42-skeleton-v72.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Bug Fixes

* keep typed text out of the Slack log, and build the web chat with the Studio SDK ([#1070](https://github.com/tai42ai/tai42/issues/1070)) ([5c4813a](https://github.com/tai42ai/tai42/commit/5c4813a2dbb4f75a67b4f5e6187ee69a3a5d93ef))


### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))


### Dependencies

* core/skeleton/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* core/skeleton/pyproject.toml: `tai42-kit[llm,jq,uvicorn,redis,postgres]>=45.0,<46` ’ `tai42-kit[llm,jq,uvicorn,redis,postgres]>=46.0,<47`
* core/skeleton/pyproject.toml: `tai42-cli>=38.0,<39` ’ `tai42-cli>=39.0,<40`
* core/skeleton/pyproject.toml: `tai42-toolbox>=13.0,<14` ’ `tai42-toolbox>=14.0,<15`
* core/skeleton/pyproject.toml: `tai42-kit[monitoring]>=45.0,<46` ’ `tai42-kit[monitoring]>=46.0,<47`
* core/skeleton/pyproject.toml: `tai42-kit[anthropic,google,mistral,ollama,xai]>=45.0,<46` ’ `tai42-kit[anthropic,google,mistral,ollama,xai]>=46.0,<47`
</details>

<details><summary>tai42-storage-github: 9.0.1</summary>

## [9.0.1](https://github.com/tai42ai/tai42/compare/tai42-storage-github-v9.0.0...tai42-storage-github-v9.0.1) (2027-01-02)


### Dependencies

* plugins/storage-github/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/storage-github/pyproject.toml: `tai42-kit>=45.0,<46` ’ `tai42-kit>=46.0,<47`
* plugins/storage-github/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/storage-github/src/tai42_storage_github/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-storage-local: 11.0.1</summary>

## [11.0.1](https://github.com/tai42ai/tai42/compare/tai42-storage-local-v11.0.0...tai42-storage-local-v11.0.1) (2027-01-02)


### Dependencies

* plugins/storage-local/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/storage-local/pyproject.toml: `tai42-kit>=45.0,<46` ’ `tai42-kit>=46.0,<47`
* plugins/storage-local/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/storage-local/src/tai42_storage_local/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-storage-s3: 11.0.1</summary>

## [11.0.1](https://github.com/tai42ai/tai42/compare/tai42-storage-s3-v11.0.0...tai42-storage-s3-v11.0.1) (2027-01-02)


### Dependencies

* plugins/storage-s3/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/storage-s3/pyproject.toml: `tai42-kit>=45.0,<46` ’ `tai42-kit>=46.0,<47`
* plugins/storage-s3/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/storage-s3/src/tai42_storage_s3/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-toolbox: 14.0.0</summary>

## [14.0.0](https://github.com/tai42ai/tai42/compare/tai42-toolbox-v13.0.0...tai42-toolbox-v14.0.0) (2027-01-02)


###   BREAKING CHANGES

* names of four packages are imported from a new place, some are gone or take other arguments, and two manifest keys are gone. No old place has an alias. Contract, tai42_contract:
    - tai42_contract.tools.AppTools is now tai42_contract.app.AppTools.
    - tai42_contract.tools.retry is now tai42_contract.retry. FailureState, RetryLevel, ToolRetry,
      caller_stop, caller_stopped, failure_state, failure_state_scope, note_failure_state,
      note_retry_in_vain, raised_state and retry_in_vain of tai42_contract.tools are now in
      tai42_contract.retry.
    - DeliveryAddress, get_park_completion, set_park_completion and reset_park_completion of
      tai42_contract.interactions and of tai42_contract.interactions.continuation are now in
      tai42_contract.tools.
    - tai42_contract.app.responses is now tai42_contract.responses.
    - tai42_contract.app.handle is now tai42_contract.app_handle. tai42_contract.app.tai42_app and
      tai42_contract.tai42_app stand.
    Manifest, in tai42_contract.manifest and tai42_skeleton.manifest:
    - The keys static_dir and tools_module_title_map are gone, and a manifest that names one is
      refused. Take the line out. A module's title is given by Manifest.find_title.
    Kit, tai42_kit:
    - advance_client_epoch and current_client_epoch of tai42_kit.clients and tai42_kit.clients.base
      are now in tai42_kit.client_epoch.
    - tai42_kit.clients.epoch_watch is gone. Its EpochWatcher, watch_client_epoch and
      tell_epoch_watchers are now in tai42_kit.client_epoch.
    - current_user, current_user_of_record, run_jq_bounded and run_jq_first of tai42_kit.utils.data
      are now in tai42_kit.utils.data.jq_util.
    - tai42_kit.utils.data.argument_schema is now
      tai42_kit.utils.data.json_schema_util.argument_schema.
    WhatsApp channel, tai42_channel_whatsapp:
    - tai42_channel_whatsapp.channel.template_params is now tai42_channel_whatsapp.template_params.
    - send_request of tai42_channel_whatsapp.graph and graph_call of tai42_channel_whatsapp.connection
      need one more argument, asked: the words that name the call in its error, as
      "the read receipt".
    Skeleton, tai42_skeleton:
    - installed_plugin_entries and all_migration_entries of tai42_skeleton.db and of
      tai42_skeleton.db.discovery are gone. Read discover_plugin_chains().entries and
      discover_all_migration_chains().entries of tai42_skeleton.db.discovery.
    - owned_rows_pool of tai42_skeleton.db.owned_rows is gone. Call require_owned_rows of
      tai42_skeleton.db.owned_rows, then open skeleton_reading(None) of tai42_skeleton.db.reads or
      skeleton_transaction() of tai42_skeleton.db.transactions.
    - read_owned_rows and remove_owned_rows of tai42_skeleton.db.owned_rows no longer take store, their
      first argument.
    - write_cursor of tai42_skeleton.versioning.transaction no longer takes pool.
    - sessions_read of tai42_skeleton.sessions.store is gone. Use skeleton_reading(None) of
      tai42_skeleton.db.reads.
    - SubmittedCheckRejectedError of tai42_skeleton.interactions.reaction is now in
      tai42_skeleton.interactions.declined_submit, and is made with the form's interaction_id before
      the errors.
    - RouteAction of tai42_skeleton.app.route_registry.route_action is now in
      tai42_contract.app.facets.routing.
    - PreconditionFailedError of tai42_skeleton.operations and tai42_skeleton.operations.errors is
      gone. Nothing raised it.
    - FleetLockLostError of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.exclusive.
    - ExitHold and ExitRefusal of tai42_skeleton.app.bus are now in tai42_skeleton.app.bus.exit_latch.
    - FleetResult, LastOp, LocalApplyResult, OpOutcome, SlotLostError, TRANSPORT_ERRORS,
      UnknownFleetTargetsError, WorkerIdentity, WorkerKind, WorkerResult, WorkerRow, WorkerState,
      _PresenceValue and presence_fresh of tai42_skeleton.app.bus are now in
      tai42_skeleton.app.bus.models.
    - WorkerBus of tai42_skeleton.app.bus is now in tai42_skeleton.app.bus.worker_bus.
    - check and synthesize_path of tai42_skeleton.authz are now in tai42_skeleton.authz.check.
    - BackupRegistry of tai42_skeleton.backup is now in tai42_skeleton.backup.registry.
    - register_core_sections of tai42_skeleton.backup is now in tai42_skeleton.backup.sections.
    - ChannelRegistry of tai42_skeleton.channels is now in tai42_skeleton.channels.registry.
    - ConnectionRefusedByResolverError and ConnectorError of tai42_skeleton.connectors are now in
      tai42_contract.connectors.errors.
    - ConnectionRecord and ConnectorRef of tai42_skeleton.connectors are now in
      tai42_contract.connectors.models.
    - ConnectorTokenStore of tai42_skeleton.connectors is now in tai42_contract.connectors.store.
    - ConnectorAuthExpiredError, ConnectorConnectionError, ConnectorInsufficientScopeError,
      ConnectorReconnectRequiredError, ConnectorRefreshFailingError, force_refresh and serve_record of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.refresh.
    - resolve_connection, resolve_named_connection and resolve_shared_connection of
      tai42_skeleton.connectors are now in tai42_skeleton.connectors.runtime.resolver.
    - ConnectorTokenStore of tai42_skeleton.connectors.store is now in
      tai42_contract.connectors.store.
    - token_store of tai42_skeleton.connectors.store is now in
      tai42_skeleton.connectors.store.redis_pg.
    - get_conversations_manager of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.cache.
    - record_delivery_status and redrive_pending of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery.
    - start_delivery_sweep and stop_delivery_sweep of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.delivery_sweep.
    - pending_messages of tai42_skeleton.conversations is now in tai42_skeleton.conversations.pending.
    - send_recorded of tai42_skeleton.conversations is now in tai42_skeleton.conversations.sends.
    - ConversationsSettings of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.settings.
    - submit_api_message of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.api_door.
    - accept_reaction and submit_event of tai42_skeleton.conversations are now in
      tai42_skeleton.conversations.turn.event_door.
    - accept of tai42_skeleton.conversations is now in tai42_skeleton.conversations.turn.intake.
    - redrive_accepted of tai42_skeleton.conversations is now in
      tai42_skeleton.conversations.turn.redrive.
    - SchemaOutOfDateError and assert_chain_applied of tai42_skeleton.db are now in tai42_kit.db.
    - assert_deployment_schemas_applied of tai42_skeleton.db is now in tai42_skeleton.db.boot_gate.
    - MigrationChainDiscovery, SKELETON_COMPONENT, SkippedChain, discover_all_migration_chains,
      discover_plugin_chains and skeleton_migrations_dir of tai42_skeleton.db are now in
      tai42_skeleton.db.discovery.
    - advisory_name_lock and advisory_names_lock of tai42_skeleton.db are now in
      tai42_skeleton.db.locks.
    - not_configured_message of tai42_skeleton.db is now in tai42_skeleton.db.not_configured.
    - get_hooks_manager of tai42_skeleton.hooks is now in tai42_skeleton.hooks.cache.
    - parse_any_payload of tai42_skeleton.hooks is now in tai42_skeleton.hooks.payload_parser.
    - HooksSettings of tai42_skeleton.hooks is now in tai42_skeleton.hooks.settings.
    - AnswerFormat, Ask, InteractionRequest, InteractionResponse and InteractionState of
      tai42_skeleton.interactions are now in tai42_contract.interactions.
    - InteractionCancelledError, InteractionLimitError and InteractionTimeoutError of
      tai42_skeleton.interactions are now in tai42_skeleton.interactions.ask.errors.
    - ask of tai42_skeleton.interactions is now in tai42_skeleton.interactions.helper.
    - InteractionsSettings and interactions_settings of tai42_skeleton.interactions are now in
      tai42_skeleton.interactions.settings.
    - InteractionStore of tai42_skeleton.interactions is now in tai42_skeleton.interactions.store.
    - StoredJqLibrary of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.holder.
    - JQ_FILE_SUFFIX, LIBRARY_DIR_ID, LIBRARY_FILES_DIR_ID, TEMPLATE_FILES_DIR_ID, template_file_id,
      template_name and uploaded_file_id of tai42_skeleton.jq_library are now in
      tai42_skeleton.jq_library.places.
    - stored_text of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.reads.
    - library_sources of tai42_skeleton.jq_library is now in tai42_skeleton.jq_library.sources.
    - JqLibraryChanges, LIBRARY_LOCK_NAME, LibraryWrite, StoredLibraryFiles, checked_library_files,
      checked_library_write, rendered_library_files and template_library_file of
      tai42_skeleton.jq_library are now in tai42_skeleton.jq_library.writes.
    - register_operation_route of tai42_skeleton.operations is now in
      tai42_skeleton.operations.adapter.
    - OPERATION_ATTR, operation and operation_metadata_of of tai42_skeleton.operations are now in
      tai42_skeleton.operations.decorator.
    - BadRequestError, ConflictError, ForbiddenError, LimitReachedError, NotFoundError,
      NotSupportedError, OperationFailedError, PayloadTooLargeError, PermissionDeniedError,
      UpstreamError and ValidationRejectedError of tai42_skeleton.operations are now in
      tai42_skeleton.operations.errors.
    - project_operations of tai42_skeleton.operations is now in tai42_skeleton.operations.projection.
    - operation_leaf_modules and reregister_operations of tai42_skeleton.operations are now in
      tai42_skeleton.operations.registration.
    - OperationMetadata, OperationRegistry and operation_registry of tai42_skeleton.operations are now
      in tai42_skeleton.operations.registry.
    - model_call of tai42_skeleton.operations.model_call is now in
      tai42_skeleton.operations.model_call.operation.
    - BadRequestError, ConflictError, NotFoundError and NotSupportedError of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.errors.
    - apply_preset_seeds and create_preset of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.create.
    - delete_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.delete.
    - PresetCreate, PresetRename, PresetRollback, PresetValidate, PresetVersionSave and
      PresetVersionTags of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.models.
    - preset_registration, share_preset and unshare_preset of tai42_skeleton.operations.presets are
      now in tai42_skeleton.operations.presets.ownership.
    - get_preset, get_version, list_presets, list_versions and preset_referees of
      tai42_skeleton.operations.presets are now in tai42_skeleton.operations.presets.read.
    - read_edit_extensions, read_input_map, read_input_schema, read_output_map, read_output_schema and
      read_state_binding of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.readers.
    - rename_preset of tai42_skeleton.operations.presets is now in
      tai42_skeleton.operations.presets.rename.
    - validate_preset and validate_version of tai42_skeleton.operations.presets are now in
      tai42_skeleton.operations.presets.validate.
    - rollback_preset, save_version and set_preset_version_tags of tai42_skeleton.operations.presets
      are now in tai42_skeleton.operations.presets.versions.
    - act_refusals, acting_owns, acts_as_every_owner, check_act, check_acts, check_principal_act,
      check_principal_acts, check_share_with, records_in_reach, records_permitting and
      records_permitting_principal of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.check.
    - owners_upsert and owners_write of tai42_skeleton.ownership are now in
      tai42_skeleton.ownership.owner_write.
    - OwnershipRegistry of tai42_skeleton.ownership is now in tai42_skeleton.ownership.registry.
    - acting_owner, creating_owner, owned_create and owned_writes of tai42_skeleton.ownership are now
      in tai42_skeleton.ownership.standing.
    - PresetSpec of tai42_skeleton.presets is now in tai42_contract.presets.
    - preset_bind of tai42_skeleton.presets is now in tai42_skeleton.presets.bind.
    - PresetDefinitionError, check_preset_body and preset_body_save of tai42_skeleton.presets are now
      in tai42_skeleton.presets.definition.
    - PresetManager of tai42_skeleton.presets is now in tai42_skeleton.presets.manager.
    - PresetStoreView and preset_store of tai42_skeleton.presets are now in
      tai42_skeleton.presets.store.
    - current_state_context and state_context of tai42_skeleton.states are now in
      tai42_skeleton.states.context.
    - STATES_COMPONENT and states_store_configured of tai42_skeleton.states are now in
      tai42_skeleton.states.db.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states is now in tai42_skeleton.states.service.service.
    - PostgresStatesStore of tai42_skeleton.states is now in tai42_skeleton.states.store.store.
    - current_state_context and state_context of tai42_skeleton.states.service are now in
      tai42_skeleton.states.context.
    - StatesAttachReconcilerRegistry, StatesAttachValidatorRegistry and StatesConsumerListerRegistry
      of tai42_skeleton.states.service are now in tai42_skeleton.states.service.registries.
    - StatesService of tai42_skeleton.states.service is now in tai42_skeleton.states.service.service.
    - make_cursor, make_row_cursor and split_row_cursor of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.cursors.
    - store_settings_default_retention and store_settings_retention of tai42_skeleton.states.store are
      now in tai42_skeleton.states.store.retention.
    - PostgresStatesStore of tai42_skeleton.states.store is now in tai42_skeleton.states.store.store.
    - stamp_trace and trace_stamp of tai42_skeleton.states.store are now in
      tai42_skeleton.states.store.trace.
    - readiness_targets of tai42_skeleton.tool_meta is now in tai42_skeleton.tool_meta.readiness.
    - PostgresToolMetaStore and tool_meta_store of tai42_skeleton.tool_meta are now in
      tai42_skeleton.tool_meta.store.
    - lc_tool_to_func of tai42_skeleton.tools is now in tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - ToolExtrasRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.extras.
    - ToolPauseRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.pause_registry.
    - ToolRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.registry.
    - ToolRunKindRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.run_kind_registry.
    - TemplateRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.template_refs.
    - ToolTierRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tier.
    - ToolRefsRegistry of tai42_skeleton.tools is now in tai42_skeleton.tools.tool_refs.
    - lc_tool_to_func of tai42_skeleton.tools.adapters is now in
      tai42_skeleton.tools.adapters.lc_tool_to_func.
    - mcp_tool_call_wrapper and mcp_tool_to_func of tai42_skeleton.tools.adapters are now in
      tai42_skeleton.tools.adapters.mcp_tool_to_func.
    - FunctionTool of tai42_skeleton.tools.binding is now in fastmcp.tools.function_tool.
    - UnknownToolError of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.errors.
    - ToolBinding of tai42_skeleton.tools.binding is now in tai42_skeleton.tools.binding.facet.
    - VersionedStore of tai42_skeleton.versioning is now in tai42_contract.versioning.
    - readiness_targets of tai42_skeleton.versioning is now in tai42_skeleton.versioning.readiness.
    - PostgresVersionedStore and versioned_store of tai42_skeleton.versioning are now in
      tai42_skeleton.versioning.store.

### Code Refactoring

* no module of contract, kit, skeleton or WhatsApp loads itself through a start file ([#1068](https://github.com/tai42ai/tai42/issues/1068)) ([8454cde](https://github.com/tai42ai/tai42/commit/8454cdeb6409a527a0ee1314d35ad734d031b372))


### Dependencies

* plugins/toolbox/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/toolbox/pyproject.toml: `tai42-kit>=45.0,<46` ’ `tai42-kit>=46.0,<47`
* plugins/toolbox/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/toolbox/src/tai42_toolbox/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-tools-elevenlabs: 3.0.1</summary>

## [3.0.1](https://github.com/tai42ai/tai42/compare/tai42-tools-elevenlabs-v3.0.0...tai42-tools-elevenlabs-v3.0.1) (2027-01-02)


### Dependencies

* plugins/tools-elevenlabs/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/tools-elevenlabs/pyproject.toml: `tai42-kit[curl]>=45.0,<46` ’ `tai42-kit[curl]>=46.0,<47`
* plugins/tools-elevenlabs/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/tools-elevenlabs/src/tai42_tools_elevenlabs/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-tools-github: 8.0.1</summary>

## [8.0.1](https://github.com/tai42ai/tai42/compare/tai42-tools-github-v8.0.0...tai42-tools-github-v8.0.1) (2027-01-02)


### Dependencies

* plugins/tools-github/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/tools-github/pyproject.toml: `tai42-kit[curl]>=45.0,<46` ’ `tai42-kit[curl]>=46.0,<47`
* plugins/tools-github/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/tools-github/src/tai42_tools_github/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-tools-stripe: 10.0.1</summary>

## [10.0.1](https://github.com/tai42ai/tai42/compare/tai42-tools-stripe-v10.0.0...tai42-tools-stripe-v10.0.1) (2027-01-02)


### Dependencies

* plugins/tools-stripe/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/tools-stripe/pyproject.toml: `tai42-kit[curl]>=45.0,<46` ’ `tai42-kit[curl]>=46.0,<47`
* plugins/tools-stripe/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/tools-stripe/src/tai42_tools_stripe/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-tools-twilio: 7.0.1</summary>

## [7.0.1](https://github.com/tai42ai/tai42/compare/tai42-tools-twilio-v7.0.0...tai42-tools-twilio-v7.0.1) (2027-01-02)


### Dependencies

* plugins/tools-twilio/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/tools-twilio/pyproject.toml: `tai42-kit[curl]>=45.0,<46` ’ `tai42-kit[curl]>=46.0,<47`
* plugins/tools-twilio/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/tools-twilio/src/tai42_tools_twilio/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-tools-whatsapp: 7.0.1</summary>

## [7.0.1](https://github.com/tai42ai/tai42/compare/tai42-tools-whatsapp-v7.0.0...tai42-tools-whatsapp-v7.0.1) (2027-01-02)


### Dependencies

* plugins/tools-whatsapp/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/tools-whatsapp/pyproject.toml: `tai42-kit[curl]>=45.0,<46` ’ `tai42-kit[curl]>=46.0,<47`
* plugins/tools-whatsapp/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/tools-whatsapp/src/tai42_tools_whatsapp/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-webhook-verifier-github: 5.0.1</summary>

## [5.0.1](https://github.com/tai42ai/tai42/compare/tai42-webhook-verifier-github-v5.0.0...tai42-webhook-verifier-github-v5.0.1) (2027-01-02)


### Dependencies

* plugins/webhook-verifier-github/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/webhook-verifier-github/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/webhook-verifier-github/src/tai42_webhook_verifier_github/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

<details><summary>tai42-webhook-verifier-stripe: 5.0.1</summary>

## [5.0.1](https://github.com/tai42ai/tai42/compare/tai42-webhook-verifier-stripe-v5.0.0...tai42-webhook-verifier-stripe-v5.0.1) (2027-01-02)


### Dependencies

* plugins/webhook-verifier-stripe/pyproject.toml: `tai42-contract>=47.0,<48` ’ `tai42-contract>=48.0,<49`
* plugins/webhook-verifier-stripe/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
* plugins/webhook-verifier-stripe/src/tai42_webhook_verifier_stripe/tai-plugin.yml: `>=47.0,<48` ’ `>=48.0,<49`
</details>

---
This PR was generated with [Release Please](https://github.com/googleapis/release-please). See [documentation](https://github.com/googleapis/release-please#release-please).