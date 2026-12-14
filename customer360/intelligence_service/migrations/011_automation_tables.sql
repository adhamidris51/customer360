CREATE TABLE IF NOT EXISTS automation_table_targets (
    target_id VARCHAR(128) PRIMARY KEY,
    corp_id VARCHAR(255) NOT NULL,
    display_name VARCHAR(255) NOT NULL,
    destination JSON NOT NULL,
    config JSON NOT NULL,
    months JSON NOT NULL DEFAULT (JSON_OBJECT()),
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS automation_table_batches (
    batch_id CHAR(64) PRIMARY KEY,
    report_id CHAR(32) NOT NULL,
    target_id VARCHAR(128) NOT NULL,
    client_token CHAR(36) NOT NULL,
    payload JSON NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'prepared',
    remote_ids JSON NOT NULL DEFAULT (JSON_ARRAY()),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_table_client_token (client_token),
    FOREIGN KEY (report_id) REFERENCES automation_jobs(job_id),
    FOREIGN KEY (target_id) REFERENCES automation_table_targets(target_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE IF NOT EXISTS automation_table_results (
    report_id CHAR(32) NOT NULL,
    analysis_job_id CHAR(32) NOT NULL,
    target_id VARCHAR(128) NOT NULL,
    month CHAR(7) NOT NULL,
    call_id VARCHAR(255) NOT NULL,
    status VARCHAR(16) NOT NULL,
    payload_hash CHAR(64) NOT NULL,
    record_ids JSON NOT NULL DEFAULT (JSON_ARRAY()),
    detail VARCHAR(255),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (report_id,analysis_job_id),
    INDEX ix_table_call_receipts (target_id,month,call_id),
    FOREIGN KEY (report_id) REFERENCES automation_jobs(job_id),
    FOREIGN KEY (analysis_job_id) REFERENCES automation_jobs(job_id),
    FOREIGN KEY (target_id) REFERENCES automation_table_targets(target_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
