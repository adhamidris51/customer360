CREATE TABLE IF NOT EXISTS bot_runtime_events (
    event_id CHAR(32) PRIMARY KEY,
    audit_turn_id VARCHAR(255) NOT NULL,
    sequence_no BIGINT NOT NULL,
    kind VARCHAR(255) NOT NULL,
    occurred_at DATETIME(6) NOT NULL,
    payload JSON NOT NULL,
    received_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    CONSTRAINT fk_runtime_event_turn FOREIGN KEY (audit_turn_id)
        REFERENCES bot_usage_turns(audit_turn_id) ON DELETE CASCADE,
    INDEX ix_runtime_event_turn (audit_turn_id, occurred_at, sequence_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE INDEX ix_usage_codex_thread ON bot_usage_turns (codex_thread_id);
