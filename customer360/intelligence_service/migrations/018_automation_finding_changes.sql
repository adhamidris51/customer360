-- Immutable correction receipts retain the old row and prevent stale save retries
-- from resurrecting it. Current rows remain in automation_findings.
CREATE TABLE IF NOT EXISTS automation_finding_changes (
    finding_id CHAR(32) PRIMARY KEY,
    run_id CHAR(32) NOT NULL,
    record_id VARCHAR(20) NOT NULL,
    previous_payload JSON NOT NULL,
    replacement_id CHAR(32),
    reason TEXT NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    INDEX ix_finding_changes_run (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
