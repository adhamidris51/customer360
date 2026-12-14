-- Task-session findings: the agent session saves one row per finding, keyed by
-- record_id, and code assembles each recipient deliverable from exactly the
-- rows authorized for that recipient (content separation is owned by code).
-- finding_id is the first 32 hex chars of sha256(run_id, record_id, canonical
-- payload): re-saving identical content is an idempotent no-op without a
-- client-supplied key. No foreign keys to the per-case engine tables.
CREATE TABLE IF NOT EXISTS automation_findings (
    finding_id CHAR(32) PRIMARY KEY,
    run_id CHAR(32) NOT NULL,
    automation_id CHAR(32) NOT NULL,
    record_id VARCHAR(20) NOT NULL,
    payload JSON NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    INDEX ix_automation_findings_record (record_id),
    INDEX ix_automation_findings_run (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

-- Receipts for publishing task findings to approved AI Table targets. Mirrors
-- automation_table_results for the per-case engine (which keys on job IDs and
-- cannot reference findings).
CREATE TABLE IF NOT EXISTS automation_table_finding_results (
    run_id CHAR(32) NOT NULL,
    finding_id CHAR(32) NOT NULL,
    target_id VARCHAR(128) NOT NULL,
    month CHAR(7) NOT NULL,
    finding_key VARCHAR(255) NOT NULL,
    status VARCHAR(16) NOT NULL,
    payload_hash CHAR(64) NOT NULL,
    record_ids JSON NOT NULL DEFAULT (JSON_ARRAY()),
    detail VARCHAR(255),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (run_id,finding_id),
    INDEX ix_table_finding_receipts (target_id,month,finding_key),
    FOREIGN KEY (finding_id) REFERENCES automation_findings(finding_id),
    FOREIGN KEY (target_id) REFERENCES automation_table_targets(target_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
