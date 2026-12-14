CREATE TABLE IF NOT EXISTS automation_progress (
    run_id CHAR(32) PRIMARY KEY,
    out_track_id VARCHAR(80) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    claim_token VARCHAR(64),
    lease_until DATETIME(6),
    last_update DATETIME(6),
    last_state VARCHAR(80),
    error TEXT,
    FOREIGN KEY (run_id) REFERENCES automation_runs(run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
