-- Opt-in personal daily report presentation. No task/completion state or new feed.
CREATE TABLE IF NOT EXISTS card_banks (
    bank_id CHAR(32) PRIMARY KEY,
    corp_id VARCHAR(255) NOT NULL,
    recipient_id VARCHAR(255) NOT NULL,
    business_date DATE NOT NULL,
    preview BOOLEAN NOT NULL DEFAULT FALSE,
    capability_token CHAR(64) NOT NULL,
    sections_json JSON NOT NULL,
    revision BIGINT UNSIGNED NOT NULL DEFAULT 0,
    native_created BOOLEAN NOT NULL DEFAULT FALSE,
    delivered_revision BIGINT UNSIGNED NOT NULL DEFAULT 0,
    transport_job_id CHAR(32),
    transport_revision BIGINT UNSIGNED,
    revoked_at DATETIME(6),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    UNIQUE KEY uq_card_bank_recipient_day (corp_id,recipient_id,business_date,preview),
    UNIQUE KEY uq_card_bank_capability (capability_token)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
