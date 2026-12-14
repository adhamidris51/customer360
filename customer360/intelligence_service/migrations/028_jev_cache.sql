-- On-demand signals only. No transcript copies and no automatic analysis during upserts.
CREATE TABLE IF NOT EXISTS jev_evaluation_cache (
    cache_key CHAR(64) PRIMARY KEY,
    principal_id VARCHAR(255) NOT NULL,
    result JSON NOT NULL,
    expires_at DATETIME(6) NOT NULL,
    INDEX ix_jev_expiry (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
