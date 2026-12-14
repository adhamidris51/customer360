ALTER TABLE automation_progress
    ADD COLUMN destination JSON NULL,
    ADD COLUMN last_checked DATETIME(6) NULL,
    ADD COLUMN content_hash CHAR(64) NULL,
    DROP PRIMARY KEY,
    ADD PRIMARY KEY (run_id, out_track_id),
    ADD UNIQUE KEY automation_progress_track (out_track_id);

UPDATE automation_progress p JOIN automation_runs r ON r.run_id=p.run_id
JOIN automations a ON a.automation_id=r.automation_id
SET p.last_checked=p.last_update,
    p.last_state=CONCAT(r.status,':',r.paused,':',a.revision)
WHERE p.last_update IS NOT NULL AND r.status NOT IN ('pending','running')
AND p.last_state=CONCAT(r.status,':',r.paused);
