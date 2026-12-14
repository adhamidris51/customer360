CREATE TABLE IF NOT EXISTS principals (
    principal_id VARCHAR(255) PRIMARY KEY,
    display_name VARCHAR(255),
    role VARCHAR(64) NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    access_expires_at DATETIME(6),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS principal_permissions (
    principal_id VARCHAR(255) NOT NULL,
    permission VARCHAR(100) NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (principal_id, permission),
    CONSTRAINT fk_permissions_principal FOREIGN KEY (principal_id)
        REFERENCES principals(principal_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS principal_scopes (
    principal_id VARCHAR(255) NOT NULL,
    scope_kind VARCHAR(16) NOT NULL,
    scope_value VARCHAR(255) NOT NULL DEFAULT '',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (principal_id, scope_kind, scope_value),
    CONSTRAINT fk_scopes_principal FOREIGN KEY (principal_id)
        REFERENCES principals(principal_id) ON DELETE CASCADE,
    CONSTRAINT ck_scope_kind CHECK (scope_kind IN ('all', 'agent', 'team')),
    CONSTRAINT ck_all_scope_value CHECK (scope_kind <> 'all' OR scope_value = '')
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS retrieval_sessions (
    token_hash CHAR(64) PRIMARY KEY,
    principal_id VARCHAR(255) NOT NULL,
    issued_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    expires_at DATETIME(6) NOT NULL,
    last_used_at DATETIME(6),
    revoked_at DATETIME(6),
    CONSTRAINT fk_sessions_principal FOREIGN KEY (principal_id)
        REFERENCES principals(principal_id) ON DELETE CASCADE,
    CONSTRAINT ck_session_expiry CHECK (expires_at > issued_at),
    INDEX ix_sessions_principal_expiry (principal_id, revoked_at, expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS principal_memory_documents (
    principal_id VARCHAR(255) NOT NULL,
    document_path VARCHAR(240) NOT NULL,
    content LONGTEXT NOT NULL,
    content_hash CHAR(64) NOT NULL,
    revision INT NOT NULL DEFAULT 1,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (principal_id, document_path),
    CONSTRAINT fk_memory_principal FOREIGN KEY (principal_id)
        REFERENCES principals(principal_id) ON DELETE CASCADE,
    CONSTRAINT ck_memory_revision CHECK (revision > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS customers (
    record_id VARCHAR(20) PRIMARY KEY,
    display_name VARCHAR(255),
    primary_owner VARCHAR(255),
    primary_owner_team VARCHAR(255),
    secondary_owner VARCHAR(255),
    secondary_owner_team VARCHAR(255),
    data_payload JSON NOT NULL DEFAULT (JSON_OBJECT()),
    source_updated_at DATETIME(6),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT ck_customer_record_id CHECK (REGEXP_LIKE(record_id, '^[0-9]{5,20}$'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS calls (
    call_id VARCHAR(255) PRIMARY KEY,
    record_id VARCHAR(20) NOT NULL,
    occurred_at DATETIME(6),
    agent_id VARCHAR(255),
    agent_name VARCHAR(255),
    team_name VARCHAR(255),
    department VARCHAR(100),
    region VARCHAR(100),
    duration_seconds INT NOT NULL DEFAULT 0,
    answer_status VARCHAR(100),
    transcript_version_id VARCHAR(255),
    analysis_version_id VARCHAR(255),
    projection_version INT NOT NULL DEFAULT 1,
    source_updated_at DATETIME(6),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT fk_calls_customer FOREIGN KEY (record_id)
        REFERENCES customers(record_id) ON DELETE CASCADE,
    CONSTRAINT ck_call_duration CHECK (duration_seconds >= 0),
    CONSTRAINT ck_call_projection CHECK (projection_version > 0),
    INDEX ix_calls_record_time (record_id, occurred_at, call_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS call_transcripts (
    call_id VARCHAR(255) NOT NULL,
    transcript_version_id VARCHAR(255) NOT NULL,
    transcript_text LONGTEXT,
    transcript_payload JSON NOT NULL DEFAULT (JSON_OBJECT()),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (call_id, transcript_version_id),
    CONSTRAINT fk_transcripts_call FOREIGN KEY (call_id)
        REFERENCES calls(call_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS customer_events (
    event_id VARCHAR(255) PRIMARY KEY,
    record_id VARCHAR(20) NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    occurred_at DATETIME(6),
    occurred_value VARCHAR(255),
    occurred_sort_at DATETIME(6),
    occurred_precision VARCHAR(16) NOT NULL DEFAULT 'unknown',
    source_key VARCHAR(255),
    payload JSON NOT NULL DEFAULT (JSON_OBJECT()),
    first_observed_at DATETIME(6),
    last_observed_at DATETIME(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT fk_events_customer FOREIGN KEY (record_id)
        REFERENCES customers(record_id) ON DELETE CASCADE,
    CONSTRAINT ck_event_precision CHECK (
        occurred_precision IN ('timestamp', 'date', 'month', 'observed', 'unknown')
    ),
    INDEX ix_events_record_time (record_id, occurred_sort_at, event_id),
    INDEX ix_events_type_time (event_type, occurred_sort_at, event_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS dimension_definitions (
    entity_type VARCHAR(16) NOT NULL,
    field_key VARCHAR(100) NOT NULL,
    label VARCHAR(255) NOT NULL,
    value_type VARCHAR(16) NOT NULL,
    description TEXT NOT NULL,
    filterable BOOLEAN NOT NULL DEFAULT TRUE,
    sortable BOOLEAN NOT NULL DEFAULT TRUE,
    aggregatable BOOLEAN NOT NULL DEFAULT FALSE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    definition_version INT NOT NULL DEFAULT 1,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (entity_type, field_key),
    CONSTRAINT ck_dimension_entity CHECK (entity_type IN ('customers', 'calls', 'events')),
    CONSTRAINT ck_dimension_type CHECK (
        value_type IN ('text', 'number', 'boolean', 'date', 'timestamp', 'json')
    ),
    CONSTRAINT ck_dimension_version CHECK (definition_version > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS entity_dimensions (
    entity_type VARCHAR(16) NOT NULL,
    entity_id VARCHAR(255) NOT NULL,
    field_key VARCHAR(100) NOT NULL,
    value_text LONGTEXT,
    value_number DOUBLE,
    value_boolean BOOLEAN,
    value_date DATE,
    value_timestamp DATETIME(6),
    value_json JSON,
    as_of_date DATE,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (entity_type, entity_id, field_key),
    CONSTRAINT fk_entity_dimension_definition FOREIGN KEY (entity_type, field_key)
        REFERENCES dimension_definitions(entity_type, field_key)
        ON UPDATE CASCADE ON DELETE RESTRICT,
    CONSTRAINT ck_one_dimension_value CHECK (
        (value_text IS NOT NULL) + (value_number IS NOT NULL) +
        (value_boolean IS NOT NULL) + (value_date IS NOT NULL) +
        (value_timestamp IS NOT NULL) + (value_json IS NOT NULL) <= 1
    )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS ingestion_runs (
    ingestion_id VARCHAR(255) PRIMARY KEY,
    source_kind VARCHAR(100) NOT NULL,
    source_identity VARCHAR(1024) NOT NULL,
    source_hash CHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL,
    counters JSON NOT NULL DEFAULT (JSON_OBJECT()),
    error TEXT,
    started_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    completed_at DATETIME(6),
    CONSTRAINT ck_ingestion_status CHECK (status IN ('running', 'succeeded', 'failed')),
    UNIQUE KEY uq_ingestion_source_hash (source_kind, source_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS dingtalk_identities (
    corp_id VARCHAR(255) NOT NULL,
    staff_id VARCHAR(255) NOT NULL,
    principal_id VARCHAR(255) NOT NULL,
    display_name VARCHAR(255),
    crm_username VARCHAR(255),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (corp_id, staff_id),
    UNIQUE KEY uq_identity_principal (principal_id),
    UNIQUE KEY uq_identity_crm_username (crm_username),
    CONSTRAINT fk_identity_principal FOREIGN KEY (principal_id)
        REFERENCES principals(principal_id) ON DELETE CASCADE,
    CONSTRAINT ck_identity_corp CHECK (TRIM(corp_id) <> ''),
    CONSTRAINT ck_identity_staff CHECK (TRIM(staff_id) <> ''),
    CONSTRAINT ck_identity_crm CHECK (crm_username IS NULL OR TRIM(crm_username) <> '')
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS access_requests (
    request_id VARCHAR(255) PRIMARY KEY,
    corp_id VARCHAR(255) NOT NULL,
    staff_id VARCHAR(255) NOT NULL,
    display_name VARCHAR(255),
    crm_username VARCHAR(255),
    requested_role VARCHAR(32) NOT NULL,
    department VARCHAR(8) NOT NULL,
    region VARCHAR(16),
    custom_role VARCHAR(255),
    access_reason TEXT,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    requested_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    decided_at DATETIME(6),
    decided_by VARCHAR(255),
    decision_note TEXT,
    pending_identity_key VARCHAR(521) GENERATED ALWAYS AS (
        CASE WHEN status='pending' THEN CONCAT(corp_id, ':', staff_id) ELSE NULL END
    ) STORED,
    UNIQUE KEY uq_access_request_pending (pending_identity_key),
    INDEX ix_access_requests_status_time (status, requested_at),
    CONSTRAINT fk_access_request_decider FOREIGN KEY (decided_by)
        REFERENCES principals(principal_id) ON DELETE SET NULL,
    CONSTRAINT ck_access_request_status CHECK (
        status IN ('pending', 'approved', 'rejected', 'cancelled')
    ),
    CONSTRAINT ck_access_request_role CHECK (
        requested_role IN ('agent', 'team_leader', 'sales_manager', 'operations', 'other')
    ),
    CONSTRAINT ck_access_request_department CHECK (department IN ('primary', 'secondary')),
    CONSTRAINT ck_access_request_region CHECK (
        region IS NULL OR CHAR_LENGTH(region) BETWEEN 1 AND 16
    ),
    CONSTRAINT ck_access_request_handler CHECK (
        requested_role NOT IN ('agent', 'team_leader')
        OR (crm_username IS NOT NULL AND TRIM(crm_username) <> '')
    ),
    CONSTRAINT ck_access_request_custom_role CHECK (
        requested_role <> 'other'
        OR (custom_role IS NOT NULL AND TRIM(custom_role) <> '')
    )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS access_audit_events (
    audit_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    actor_principal_id VARCHAR(255),
    target_principal_id VARCHAR(255),
    event_type VARCHAR(100) NOT NULL,
    details JSON NOT NULL DEFAULT (JSON_OBJECT()),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT fk_audit_actor FOREIGN KEY (actor_principal_id)
        REFERENCES principals(principal_id) ON DELETE SET NULL,
    CONSTRAINT fk_audit_target FOREIGN KEY (target_principal_id)
        REFERENCES principals(principal_id) ON DELETE SET NULL,
    INDEX ix_access_audit_target_time (target_principal_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS access_notification_outbox (
    notification_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    corp_id VARCHAR(255) NOT NULL,
    staff_id VARCHAR(255) NOT NULL,
    event_type VARCHAR(255) NOT NULL,
    title VARCHAR(255) NOT NULL,
    message TEXT NOT NULL,
    action_url VARCHAR(2048),
    dedupe_key VARCHAR(768),
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    delivered_at DATETIME(6),
    UNIQUE KEY uq_notification_dedupe (dedupe_key),
    INDEX ix_notification_status_time (status, created_at),
    CONSTRAINT ck_notification_status CHECK (status IN ('pending', 'delivered', 'failed')),
    CONSTRAINT ck_notification_attempts CHECK (attempts >= 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS bot_usage_turns (
    audit_turn_id VARCHAR(255) PRIMARY KEY,
    principal_id VARCHAR(255),
    corp_id VARCHAR(255) NOT NULL,
    staff_id VARCHAR(255) NOT NULL,
    display_name VARCHAR(255),
    role VARCHAR(64),
    conversation_type VARCHAR(16) NOT NULL,
    conversation_id_hash CHAR(64) NOT NULL,
    source_message_id_hash CHAR(64) NOT NULL,
    access_status VARCHAR(64) NOT NULL,
    scope_snapshot JSON NOT NULL DEFAULT (JSON_OBJECT()),
    model VARCHAR(255),
    codex_thread_id VARCHAR(255),
    codex_turn_id VARCHAR(255),
    status VARCHAR(16) NOT NULL DEFAULT 'accepted',
    response_title TEXT,
    response_text LONGTEXT,
    error_code VARCHAR(255),
    error_text TEXT,
    input_tokens BIGINT,
    cached_input_tokens BIGINT,
    output_tokens BIGINT,
    reasoning_output_tokens BIGINT,
    total_tokens BIGINT,
    received_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    model_started_at DATETIME(6),
    first_response_at DATETIME(6),
    completed_at DATETIME(6),
    first_response_ms BIGINT,
    total_latency_ms BIGINT,
    UNIQUE KEY uq_usage_source_message (source_message_id_hash),
    INDEX ix_usage_received (received_at),
    INDEX ix_usage_principal_received (principal_id, received_at),
    INDEX ix_usage_status_received (status, received_at),
    INDEX ix_usage_codex_turn (codex_turn_id),
    CONSTRAINT fk_usage_principal FOREIGN KEY (principal_id)
        REFERENCES principals(principal_id) ON DELETE SET NULL,
    CONSTRAINT ck_usage_status CHECK (
        status IN ('accepted','running','completed','failed','rate_limited','reset','resolved')
    ),
    CONSTRAINT ck_usage_conversation CHECK (conversation_type IN ('direct','group','other'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS bot_usage_messages (
    message_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    audit_turn_id VARCHAR(255) NOT NULL,
    source_message_id_hash CHAR(64) NOT NULL,
    sequence_no INT NOT NULL,
    message_text LONGTEXT NOT NULL,
    is_steered BOOLEAN NOT NULL DEFAULT FALSE,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_usage_message_source (source_message_id_hash),
    UNIQUE KEY uq_usage_message_sequence (audit_turn_id, sequence_no),
    CONSTRAINT fk_usage_message_turn FOREIGN KEY (audit_turn_id)
        REFERENCES bot_usage_turns(audit_turn_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS bot_usage_tool_calls (
    tool_call_id VARCHAR(255) PRIMARY KEY,
    audit_turn_id VARCHAR(255),
    principal_id VARCHAR(255),
    sequence_no INT,
    tool_name VARCHAR(100) NOT NULL,
    arguments JSON NOT NULL DEFAULT (JSON_OBJECT()),
    response_payload JSON,
    status VARCHAR(16) NOT NULL,
    rows_returned INT,
    response_bytes BIGINT,
    has_more BOOLEAN NOT NULL DEFAULT FALSE,
    next_cursor TEXT,
    was_truncated BOOLEAN NOT NULL DEFAULT FALSE,
    duration_ms BIGINT NOT NULL,
    error_code VARCHAR(255),
    error_text TEXT,
    started_at DATETIME(6) NOT NULL,
    completed_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    INDEX ix_tool_turn_sequence (audit_turn_id, sequence_no),
    INDEX ix_tool_principal_started (principal_id, started_at),
    CONSTRAINT fk_tool_turn FOREIGN KEY (audit_turn_id)
        REFERENCES bot_usage_turns(audit_turn_id) ON DELETE SET NULL,
    CONSTRAINT fk_tool_principal FOREIGN KEY (principal_id)
        REFERENCES principals(principal_id) ON DELETE SET NULL,
    CONSTRAINT ck_tool_status CHECK (status IN ('completed','failed'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS runtime_assets (
    asset_id VARCHAR(255) PRIMARY KEY,
    asset_type VARCHAR(16) NOT NULL,
    asset_path VARCHAR(512) NOT NULL,
    display_name VARCHAR(255) NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    published_revision_id VARCHAR(255),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_runtime_asset_path (asset_path),
    CONSTRAINT ck_runtime_asset_type CHECK (asset_type IN ('instruction','skill'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS runtime_asset_revisions (
    revision_id VARCHAR(255) PRIMARY KEY,
    asset_id VARCHAR(255) NOT NULL,
    revision_number INT NOT NULL,
    content LONGTEXT NOT NULL,
    content_hash CHAR(64) NOT NULL,
    created_by VARCHAR(255),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_runtime_asset_revision (asset_id, revision_number),
    CONSTRAINT fk_runtime_revision_asset FOREIGN KEY (asset_id)
        REFERENCES runtime_assets(asset_id) ON DELETE CASCADE,
    CONSTRAINT fk_runtime_revision_creator FOREIGN KEY (created_by)
        REFERENCES principals(principal_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

