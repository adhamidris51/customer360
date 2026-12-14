-- Opt-in rendered documents. No existing reports/cards are converted.
CREATE TABLE IF NOT EXISTS detail_views (
    view_id CHAR(32) PRIMARY KEY,
    request_key VARCHAR(255) NOT NULL,
    content_hash CHAR(64) NOT NULL,
    capability_token CHAR(64) NOT NULL,
    document_json JSON NOT NULL,
    source_reference VARCHAR(255) NOT NULL,
    expires_at DATETIME(6),
    revoked_at DATETIME(6),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_detail_view_request (request_key),
    UNIQUE KEY uq_detail_view_capability (capability_token)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
