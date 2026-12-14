-- Durable owner notifications. Claim before send. Ambiguous outcomes are never replayed.
CREATE TABLE IF NOT EXISTS automation_notifications (
    notification_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id CHAR(32) NOT NULL,
    automation_id CHAR(32) NOT NULL,
    kind VARCHAR(24) NOT NULL,
    destination JSON,
    title VARCHAR(255) NOT NULL,
    message TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    last_error VARCHAR(1000),
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    delivered_at DATETIME(6),
    INDEX ix_automation_notifications_pending (status,notification_id),
    UNIQUE KEY uq_automation_notifications_run_kind (run_id,kind)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
