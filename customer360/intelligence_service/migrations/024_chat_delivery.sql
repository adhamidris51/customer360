-- Chat-authored packages share the existing delivery jobs and per-part receipts.
CREATE TABLE IF NOT EXISTS chat_delivery_batches (
    batch_id CHAR(32) PRIMARY KEY,
    owner_id VARCHAR(255) NOT NULL,
    corp_id VARCHAR(255) NOT NULL,
    request_key VARCHAR(255) NOT NULL,
    content_hash CHAR(64) NOT NULL,
    origin JSON NOT NULL,
    settled_at DATETIME(6),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    FOREIGN KEY (owner_id) REFERENCES principals(principal_id),
    UNIQUE KEY uq_chat_delivery_request (owner_id,request_key),
    INDEX ix_chat_delivery_unsettled (settled_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
ALTER TABLE automation_jobs MODIFY run_id CHAR(32) NULL,
    ADD COLUMN batch_id CHAR(32) NULL,
    ADD CONSTRAINT fk_job_chat_delivery FOREIGN KEY (batch_id) REFERENCES chat_delivery_batches(batch_id),
    ADD UNIQUE KEY uq_chat_delivery_item (batch_id,item_key);
ALTER TABLE automation_notifications MODIFY run_id CHAR(32) NULL,
    MODIFY automation_id CHAR(32) NULL,
    ADD COLUMN batch_id CHAR(32) NULL,
    ADD UNIQUE KEY uq_chat_delivery_notification (batch_id,kind);
