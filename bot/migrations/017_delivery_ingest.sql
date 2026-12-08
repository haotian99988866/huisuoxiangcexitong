-- Startup checks these columns/index before adding them; do not reapply ALTERs.
ALTER TABLE delivery_media
    ADD COLUMN file_unique_id VARCHAR(128) NULL,
    ADD COLUMN content_sha256 CHAR(64) NULL,
    ADD COLUMN ingest_status VARCHAR(16) NOT NULL DEFAULT 'ready',
    ADD INDEX idx_delivery_exact (venue_id,file_unique_id);

CREATE TABLE IF NOT EXISTS delivery_ingest_jobs (
    venue_id INT NOT NULL,
    channel_id VARCHAR(40) NOT NULL,
    job_key VARCHAR(80) NOT NULL,
    media_group_id VARCHAR(64) NULL,
    message_id BIGINT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    received_at DATETIME(6) NOT NULL,
    retry_at DATETIME(6) NULL,
    error VARCHAR(500) NULL,
    PRIMARY KEY (venue_id,channel_id,job_key),
    INDEX idx_delivery_ingest_pending (status,received_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
