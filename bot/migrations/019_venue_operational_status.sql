CREATE TABLE IF NOT EXISTS venue_operational_status (
    venue_id INT PRIMARY KEY,
    status VARCHAR(16) NOT NULL,
    revision INT NOT NULL DEFAULT 0,
    updated_by BIGINT NULL,
    updated_at DATETIME NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS venue_operational_status_audit (
    request_id CHAR(32) PRIMARY KEY,
    request_hash CHAR(64) NOT NULL,
    actor_id BIGINT NOT NULL,
    venue_id INT NOT NULL,
    before_status VARCHAR(16) NOT NULL,
    after_status VARCHAR(16) NOT NULL,
    created_at DATETIME NOT NULL,
    INDEX venue_status_audit_history(venue_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT IGNORE INTO venue_operational_status (venue_id, status, revision)
VALUES (1,'unknown',0),(2,'unknown',0),(3,'unknown',0),
       (4,'unknown',0),(5,'paused',0),(6,'unknown',0);
