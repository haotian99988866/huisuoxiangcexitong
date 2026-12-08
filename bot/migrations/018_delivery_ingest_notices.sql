-- Startup checks these columns before adding them; do not reapply ALTERs.
ALTER TABLE delivery_ingest_jobs
    ADD COLUMN notice_status VARCHAR(16) NOT NULL DEFAULT 'none',
    ADD COLUMN notice_error VARCHAR(64) NULL,
    ADD COLUMN notice_retry_at DATETIME(6) NULL;
