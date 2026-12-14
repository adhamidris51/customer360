ALTER TABLE automation_jobs
    ADD COLUMN retry_count INT NOT NULL DEFAULT 0,
    ADD COLUMN retry_at DATETIME(6) NULL;
