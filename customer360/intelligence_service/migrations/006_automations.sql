CREATE TABLE IF NOT EXISTS automations (
    automation_id CHAR(32) PRIMARY KEY,
    owner_id VARCHAR(255) NOT NULL,
    corp_id VARCHAR(255) NOT NULL,
    name VARCHAR(255) NOT NULL,
    revision INT NOT NULL,
    definition JSON NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    next_run_at DATETIME(6),
    last_source_id VARCHAR(255),
    watermark_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (owner_id) REFERENCES principals(principal_id),
    INDEX ix_automation_due (enabled,next_run_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS automation_runs (
    run_id CHAR(32) PRIMARY KEY,
    automation_id CHAR(32) NOT NULL,
    request_key VARCHAR(255) NOT NULL,
    definition JSON NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    paused BOOLEAN NOT NULL DEFAULT FALSE,
    since_at DATETIME(6) NOT NULL,
    through_at DATETIME(6) NOT NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    started_at DATETIME(6),
    completed_at DATETIME(6),
    FOREIGN KEY (automation_id) REFERENCES automations(automation_id),
    UNIQUE KEY uq_automation_trigger (automation_id,request_key),
    INDEX ix_automation_runs_status (status,created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS automation_jobs (
    job_id CHAR(32) PRIMARY KEY,
    run_id CHAR(32) NOT NULL,
    phase VARCHAR(32) NOT NULL,
    item_key VARCHAR(255) NOT NULL,
    record_id VARCHAR(20),
    payload JSON NOT NULL,
    result JSON,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    attempt INT NOT NULL DEFAULT 0,
    claim_token VARCHAR(255),
    worker_id VARCHAR(255),
    heartbeat_at DATETIME(6),
    error TEXT,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    started_at DATETIME(6),
    completed_at DATETIME(6),
    FOREIGN KEY (run_id) REFERENCES automation_runs(run_id),
    UNIQUE KEY uq_automation_item (run_id,phase,item_key),
    INDEX ix_automation_customer_results (record_id,phase,status,completed_at),
    INDEX ix_automation_job_claim (status,created_at),
    INDEX ix_automation_job_run (run_id,phase,status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS automation_worker_status (
    worker_id VARCHAR(255) PRIMARY KEY,
    heartbeat_at DATETIME(6) NOT NULL,
    metrics JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS automation_retrieval_sessions (
    token_hash CHAR(64) PRIMARY KEY,
    job_id CHAR(32) NOT NULL,
    FOREIGN KEY (token_hash) REFERENCES retrieval_sessions(token_hash) ON DELETE CASCADE,
    FOREIGN KEY (job_id) REFERENCES automation_jobs(job_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS automation_report_members (
    job_id CHAR(32) NOT NULL,
    record_id VARCHAR(20) NOT NULL,
    PRIMARY KEY (job_id,record_id),
    FOREIGN KEY (job_id) REFERENCES automation_jobs(job_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
CREATE TABLE IF NOT EXISTS automation_deliveries (
    job_id CHAR(32) NOT NULL,
    part_key VARCHAR(255) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'sending',
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    accepted_at DATETIME(6),
    PRIMARY KEY (job_id,part_key),
    FOREIGN KEY (job_id) REFERENCES automation_jobs(job_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
