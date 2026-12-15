"""Administrator-managed public operating status for club venues."""
from datetime import datetime
import hashlib
import json
import re
import threading

import pymysql

from db import get_conn
from visit_stats import admin_ids

VENUE_IDS = {1, 2, 3, 4, 5, 6}
STATUSES = {"open", "paused"}

_schema_lock = threading.Lock()
_tables_ready = False


def ensure_tables():
    global _tables_ready
    if _tables_ready:
        return
    with _schema_lock:
        if _tables_ready:
            return
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """CREATE TABLE IF NOT EXISTS venue_operational_status (
                        venue_id INT PRIMARY KEY,
                        status VARCHAR(16) NOT NULL,
                        revision INT NOT NULL DEFAULT 0,
                        updated_by BIGINT NULL,
                        updated_at DATETIME NULL
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
                )
                cur.execute(
                    """CREATE TABLE IF NOT EXISTS venue_operational_status_audit (
                        request_id CHAR(32) PRIMARY KEY,
                        request_hash CHAR(64) NOT NULL,
                        actor_id BIGINT NOT NULL,
                        venue_id INT NOT NULL,
                        before_status VARCHAR(16) NOT NULL,
                        after_status VARCHAR(16) NOT NULL,
                        created_at DATETIME NOT NULL,
                        INDEX venue_status_audit_history(venue_id, created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
                )
                cur.execute(
                    """INSERT IGNORE INTO venue_operational_status
                        (venue_id, status, revision)
                        VALUES (1,'unknown',0),(2,'unknown',0),(3,'unknown',0),
                               (4,'unknown',0),(5,'paused',0),(6,'unknown',0)"""
                )
            conn.commit()
        finally:
            conn.close()
        _tables_ready = True


def _admin(actor_id):
    if actor_id not in admin_ids():
        raise ValueError("仅平台管理员可管理会所营业状态")


def overview(actor_id):
    _admin(actor_id)
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT v.id, v.name, s.status AS operational_status,
                          s.revision, s.updated_by, s.updated_at
                   FROM venues v
                   JOIN venue_operational_status s ON s.venue_id = v.id
                   WHERE v.status = 'active' AND v.id BETWEEN 1 AND 6
                   ORDER BY v.id"""
            )
            rows = cur.fetchall()
        return {
            "venues": [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "operational_status": row["operational_status"],
                    "revision": row["revision"],
                    "updated_by": row["updated_by"],
                    "updated_at": str(row["updated_at"]) if row["updated_at"] else None,
                }
                for row in rows
            ]
        }
    finally:
        conn.close()


def save(data, actor_id):
    from customer_records import RecordConflict

    _admin(actor_id)
    venue_id = data.get("venue_id")
    status = data.get("status")
    revision = data.get("revision")
    request_id = data.get("request_id")
    if type(venue_id) is not int or venue_id not in VENUE_IDS:
        raise ValueError("请选择有效的会所")
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError("请选择有效的营业状态")
    if type(revision) is not int or revision < 0 or data.get("confirmed") is not True:
        raise ValueError("请核对并确认营业状态变更")
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("操作编号无效")
    digest = hashlib.sha256(
        json.dumps(
            {key: value for key, value in data.items() if key != "init_data"},
            sort_keys=True,
            ensure_ascii=True,
        ).encode()
    ).hexdigest()
    now = datetime.now()
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT request_hash, actor_id FROM venue_operational_status_audit
                   WHERE request_id = %s""",
                (request_id,),
            )
            prior = cur.fetchone()
            if prior:
                if prior["request_hash"] != digest or prior["actor_id"] != actor_id:
                    raise RecordConflict("操作编号已用于其他内容，请刷新核对")
                return {"ok": True, "replayed": True}

            cur.execute(
                """SELECT status, revision FROM venue_operational_status
                   WHERE venue_id = %s FOR UPDATE""",
                (venue_id,),
            )
            current = cur.fetchone()
            if not current:
                raise ValueError("会所营业状态尚未初始化，请刷新后重试")
            if revision != current["revision"]:
                raise RecordConflict("营业状态已被其他管理员更新，请刷新后重试")
            if current["status"] == status:
                return {"ok": True, "unchanged": True, "revision": revision}

            cur.execute(
                """UPDATE venue_operational_status
                   SET status = %s, revision = revision + 1, updated_by = %s, updated_at = %s
                   WHERE venue_id = %s""",
                (status, actor_id, now, venue_id),
            )
            cur.execute(
                """INSERT INTO venue_operational_status_audit
                   (request_id, request_hash, actor_id, venue_id, before_status,
                    after_status, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (request_id, digest, actor_id, venue_id, current["status"], status, now),
            )
        conn.commit()
        return {"ok": True, "revision": revision + 1}
    except pymysql.err.IntegrityError as exc:
        conn.rollback()
        if exc.args[0] == 1062:
            raise RecordConflict("操作编号已存在，请使用原编号重试核对") from exc
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
