"""Durable, quiet-window delivery album registration using exact media matches."""
import logging
import os
import threading

import pymysql
from telebot import apihelper

from db import get_conn

logger = logging.getLogger(__name__)
QUIET_SECONDS = 30


def unmatched_notices_enabled():
    return os.getenv("DELIVERY_UNMATCHED_NOTICES_ENABLED") == "1"


def ensure_tables(cur):
    for column, definition in (
        ("file_unique_id", "VARCHAR(128) NULL"),
        ("content_sha256", "CHAR(64) NULL"),
        ("ingest_status", "VARCHAR(16) NOT NULL DEFAULT 'ready'"),
    ):
        cur.execute(f"SHOW COLUMNS FROM delivery_media LIKE '{column}'")
        if cur.fetchone() is None:
            cur.execute(f"ALTER TABLE delivery_media ADD COLUMN {column} {definition}")
    cur.execute("SHOW INDEX FROM delivery_media WHERE Key_name='idx_delivery_exact'")
    if not cur.fetchone():
        cur.execute("CREATE INDEX idx_delivery_exact ON delivery_media (venue_id,file_unique_id)")
    cur.execute("""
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
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    for column, definition in (
        ("notice_status", "VARCHAR(16) NOT NULL DEFAULT 'none'"),
        ("notice_error", "VARCHAR(64) NULL"),
        ("notice_retry_at", "DATETIME(6) NULL"),
    ):
        cur.execute(f"SHOW COLUMNS FROM delivery_ingest_jobs LIKE '{column}'")
        if cur.fetchone() is None:
            cur.execute(f"ALTER TABLE delivery_ingest_jobs ADD COLUMN {column} {definition}")


def enqueue(cur, venue_id, channel_id, message_id, group_id):
    key = f"g:{group_id}" if group_id else f"m:{message_id}"
    cur.execute("""
        INSERT INTO delivery_ingest_jobs
            (venue_id,channel_id,job_key,media_group_id,message_id,received_at)
        VALUES (%s,%s,%s,%s,%s,NOW(6))
        ON DUPLICATE KEY UPDATE status='pending',received_at=NOW(6),retry_at=NULL,error=NULL
    """, (venue_id, str(channel_id), key, group_id, message_id))


def exact_media_keys(row):
    return [
        (row["media_type"], field, row[field])
        for field in ("file_unique_id", "content_sha256", "file_id")
        if row.get(field)
    ]


def _existing_people(cur, rows):
    """Return all exact-match owners, including deleted profiles as tombstones."""
    owners = set()
    age = None
    for row in rows:
        if row.get("age") is not None:
            age = row["age"] if age is None else min(age, row["age"])
        keys = exact_media_keys(row)
        if not keys:
            raise ValueError("Delivery media is missing its exact file identity")
        conditions = " OR ".join(f"m.{field}=%s" for _kind, field, _value in keys)
        cur.execute(f"""
            SELECT m.person_id,m.age,p.id AS profile_id,p.merged_into_id
            FROM delivery_media m LEFT JOIN delivery_people p ON p.id=m.person_id
            WHERE m.venue_id=%s AND m.media_type=%s AND ({conditions})
        """, (row["venue_id"], row["media_type"], *(value for _kind, _field, value in keys)))
        for match in cur.fetchall():
            if match["person_id"]:
                if match["profile_id"] is None:
                    raise ValueError("Delivery media references a missing personnel profile")
                owners.add(match["merged_into_id"] or match["person_id"])
            if match["age"] is not None:
                age = match["age"] if age is None else min(age, match["age"])
    return owners, age


def register_rows(cur, rows):
    from delivery_staff import _ensure_person

    captioned = any((row.get("caption") or "").strip() for row in rows)
    units = [rows] if captioned else [[row] for row in rows]
    conflicts = []
    unmatched = False
    for unit in units:
        owners, age = _existing_people(cur, unit)
        if len(owners) > 1:
            ids = ",".join(str(ident) for ident in sorted(owners))
            conflicts.append(f"素材对应多个档案：{ids}")
            status, person_id = "conflict", None
        elif owners or all(row.get("archive_only") for row in unit) or not unmatched_notices_enabled():
            status = "ready"
            person_id = next(iter(owners)) if owners else _ensure_person(cur, unit[0])
        else:
            unmatched = True
            status, person_id = "unmatched", None
        for row in unit:
            # Conflicts stay provisional; do not merge existing personnel or CRM identities.
            cur.execute("""
                UPDATE delivery_media SET person_id=%s,ingest_status=%s,
                    age=CASE WHEN age IS NULL THEN %s WHEN %s IS NULL THEN age ELSE LEAST(age,%s) END
                WHERE id=%s
            """, (person_id if status == "ready" else row.get("person_id"),
                  status, age, age, age, row["id"]))
    if conflicts:
        return "conflict", "; ".join(conflicts)
    if unmatched:
        return "unmatched", "未匹配人员档案，请在后台建立或关联档案"
    return "done", None


def process_job(job):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            # Ingestion and finalization share this lock, including edits and late album members.
            cur.execute("SELECT id FROM venues WHERE id=%s FOR UPDATE", (job["venue_id"],))
            key = (job["venue_id"], job["channel_id"], job["job_key"])
            cur.execute("""
                SELECT *,received_at<=DATE_SUB(NOW(6),INTERVAL %s SECOND) AS settled,
                    (retry_at IS NULL OR retry_at<=NOW(6)) AS retry_ready
                FROM delivery_ingest_jobs
                WHERE venue_id=%s AND channel_id=%s AND job_key=%s FOR UPDATE
            """, (QUIET_SECONDS, *key))
            current = cur.fetchone()
            if (not current or current["status"] != "pending"
                    or not current["settled"] or not current["retry_ready"]):
                return False
            if current["media_group_id"]:
                where, value = "media_group_id=%s", current["media_group_id"]
            else:
                where, value = "message_id=%s", current["message_id"]
            cur.execute(f"""
                SELECT * FROM delivery_media
                WHERE venue_id=%s AND channel_id=%s AND {where}
                      AND media_type IN ('photo','video')
                ORDER BY message_id,id FOR UPDATE
            """, (job["venue_id"], job["channel_id"], value))
            rows = cur.fetchall()
            if not rows:
                raise ValueError("Delivery ingestion job has no media")
            status, error = register_rows(cur, rows)
            needs_notice = unmatched_notices_enabled() and status in {"unmatched", "conflict"} and any(
                not row.get("archive_only") for row in rows
            )
            notice_status = current["notice_status"]
            if needs_notice and notice_status in {"none", "cancelled"}:
                notice_status = "queued"
            elif not needs_notice and notice_status == "queued":
                notice_status = "cancelled"
            cur.execute("""
                UPDATE delivery_ingest_jobs SET status=%s,error=%s,retry_at=NULL,notice_status=%s
                WHERE venue_id=%s AND channel_id=%s AND job_key=%s
            """, (status, error, notice_status, *key))
        conn.commit()
        if status == "conflict":
            logger.warning("Delivery album ownership conflict venue=%s key=%s: %s",
                           job["venue_id"], job["job_key"], error)
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def process_pending():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT venue_id,channel_id,job_key FROM delivery_ingest_jobs
                WHERE status='pending' AND received_at<=DATE_SUB(NOW(6),INTERVAL %s SECOND)
                    AND (retry_at IS NULL OR retry_at<=NOW(6))
                ORDER BY received_at LIMIT 20
            """, (QUIET_SECONDS,))
            jobs = cur.fetchall()
    finally:
        conn.close()
    processed = []
    for job in jobs:
        try:
            if process_job(job):
                processed.append(job["venue_id"])
        except (pymysql.MySQLError, ValueError, RuntimeError) as exc:
            logger.exception("Delivery album registration failed venue=%s key=%s",
                             job["venue_id"], job["job_key"])
            conn = get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE delivery_ingest_jobs SET retry_at=DATE_ADD(NOW(6),INTERVAL 60 SECOND),
                            error=%s WHERE venue_id=%s AND channel_id=%s AND job_key=%s AND status='pending'
                    """, (f"归档失败：{type(exc).__name__}", job["venue_id"],
                          job["channel_id"], job["job_key"]))
                conn.commit()
            finally:
                conn.close()
    return processed


def resolve_media(venue_id, media_ids, target_id, actor_id):
    from delivery_staff import DELIVERY_VENUE_IDS, _ensure_person

    if type(venue_id) is not int or venue_id not in DELIVERY_VENUE_IDS:
        raise ValueError("请选择有效外送分类")
    if (not isinstance(media_ids, list) or not 1 <= len(media_ids) <= 10
            or any(type(ident) is not int or ident <= 0 for ident in media_ids)
            or len(set(media_ids)) != len(media_ids)):
        raise ValueError("请选择1至10条待归档媒体")
    if target_id is not None and (type(target_id) is not int or target_id <= 0):
        raise ValueError("请选择有效人员档案")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM venues WHERE id=%s FOR UPDATE", (venue_id,))
            marks = ",".join(["%s"] * len(media_ids))
            cur.execute(f"SELECT * FROM delivery_media WHERE venue_id=%s AND id IN ({marks}) ORDER BY id FOR UPDATE",
                        (venue_id, *media_ids))
            rows = cur.fetchall()
            if len(rows) != len(media_ids):
                raise ValueError("媒体已变化，请刷新")
            assigned = {row["person_id"] for row in rows}
            already_done = (len(assigned) == 1 and None not in assigned
                            and all(row["ingest_status"] == "ready" for row in rows)
                            and (target_id is None or target_id in assigned))
            if already_done:
                return {"person_id": rows[0]["person_id"], "resolved": True}
            if any(row["ingest_status"] not in {"conflict", "unmatched"}
                   or row["person_id"] is not None for row in rows):
                raise ValueError("仅能处理尚未关联档案的待建档或冲突媒体，请刷新核对")
            if target_id is not None:
                cur.execute("SELECT id FROM delivery_people WHERE id=%s AND venue_id=%s "
                            "AND deleted_at IS NULL AND merged_into_id IS NULL "
                            "AND consent_status='granted' FOR UPDATE", (target_id, venue_id))
                if cur.fetchone() is None:
                    raise ValueError("目标档案不可用")
            owners, _age = _existing_people(cur, rows)
            if owners and owners != {target_id}:
                raise ValueError("素材已属于其他档案，请先核对档案，不能覆盖原归属")
            if target_id is None:
                target_id = _ensure_person(cur, rows[0])
            cur.execute(f"UPDATE delivery_media SET person_id=%s,ingest_status='ready' WHERE id IN ({marks})",
                        (target_id, *media_ids))
            cur.execute("""INSERT INTO delivery_person_audit(person_id,actor_id,action,details)
                VALUES (%s,%s,'media_linked',%s)""",
                        (target_id, actor_id, "media_ids=" + ",".join(map(str, media_ids))))
            cur.execute("""
                UPDATE delivery_ingest_jobs j SET status='done',
                    notice_status=IF(notice_status='queued','cancelled',notice_status),error=NULL
                WHERE j.venue_id=%s AND j.status IN ('unmatched','conflict')
                  AND NOT EXISTS (
                    SELECT 1 FROM delivery_media m
                    WHERE m.venue_id=j.venue_id AND m.channel_id=j.channel_id
                      AND IF(j.media_group_id IS NULL,m.message_id=j.message_id,
                             m.media_group_id=j.media_group_id)
                      AND m.ingest_status<>'ready')
            """, (venue_id,))
        conn.commit()
        return {"person_id": target_id, "resolved": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def deliver_notices(bot):
    if not unmatched_notices_enabled():
        return
    from premium_balance import manual_owner

    conn = get_conn()
    locked = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK('delivery_ingest_notices',0) AS acquired")
            locked = bool(cur.fetchone()["acquired"])
            if not locked:
                return
            cur.execute("""SELECT MAX(notice_retry_at)>NOW(6) AS blocked
                FROM delivery_ingest_jobs WHERE notice_error='Telegram429'""")
            if cur.fetchone()["blocked"]:
                return
            cur.execute("""
                SELECT j.*,v.name AS venue_name FROM delivery_ingest_jobs j
                JOIN venues v ON v.id=j.venue_id
                WHERE j.notice_status='queued' AND j.status IN ('unmatched','conflict')
                  AND EXISTS (
                    SELECT 1 FROM delivery_media m
                    WHERE m.venue_id=j.venue_id AND m.channel_id=j.channel_id
                      AND IF(j.media_group_id IS NULL,m.message_id=j.message_id,
                             m.media_group_id=j.media_group_id)
                      AND m.person_id IS NULL AND m.archive_only=FALSE
                      AND m.ingest_status IN ('unmatched','conflict'))
                ORDER BY j.received_at LIMIT 10 FOR UPDATE
            """)
            jobs = cur.fetchall()
            if not jobs:
                return
            owner = manual_owner()
            for job in jobs:
                cur.execute("""UPDATE delivery_ingest_jobs SET notice_status='uncertain',
                    notice_error='Interrupted' WHERE venue_id=%s AND channel_id=%s AND job_key=%s""",
                            (job["venue_id"], job["channel_id"], job["job_key"]))
        conn.commit()
        lines = []
        for job in jobs:
            channel = str(job["channel_id"]).removeprefix("-100")
            label = "归属冲突" if job["status"] == "conflict" else "未匹配档案"
            lines.append(f"• {job['venue_name']} · {label}\n"
                         f"https://t.me/c/{channel}/{job['message_id']}")
        text = ("外送人员档案待维护\n\n" + "\n\n".join(lines)
                + "\n\n未自动建立新档案。请打开小程序「管理台 → 人员」，选择对应外送分类，"
                "在“待归档素材”中建立新档案或关联已有档案。"
                "\n仅按相同素材匹配，不做人脸识别；同一人更换全新照片或视频也可能需要关联。"
                "\n如已处理请忽略。")
        status, error, delay = "sent", None, None
        try:
            bot.send_message(owner, text, parse_mode=None, disable_web_page_preview=True)
        except apihelper.ApiTelegramException as exc:
            if exc.error_code == 429:
                status, error = "queued", "Telegram429"
                delay = max(5, int(exc.result_json.get("parameters", {}).get("retry_after", 30)) + 1)
                logger.warning("Delivery archive notice rate limited; wait %ss", delay)
            else:
                status, error = "failed", f"Telegram{exc.error_code}"
                logger.exception("Delivery archive notice rejected")
        except (apihelper.ApiException, OSError) as exc:
            status, error = "uncertain", type(exc).__name__
            logger.exception("Delivery archive notice outcome unconfirmed; not retrying")
        with conn.cursor() as cur:
            for job in jobs:
                cur.execute("""UPDATE delivery_ingest_jobs SET notice_status=%s,notice_error=%s
                    WHERE venue_id=%s AND channel_id=%s AND job_key=%s""",
                            (status, error, job["venue_id"], job["channel_id"], job["job_key"]))
            if delay is not None:
                cur.execute("""UPDATE delivery_ingest_jobs
                    SET notice_retry_at=DATE_ADD(NOW(6),INTERVAL %s SECOND)
                    WHERE notice_error='Telegram429'""", (delay,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            if locked:
                with conn.cursor() as cur:
                    cur.execute("SELECT RELEASE_LOCK('delivery_ingest_notices')")
        finally:
            conn.close()


def start_worker(bot):
    def run():
        while True:
            try:
                processed = process_pending() or []
                if processed:
                    from delivery_hub_sync import schedule_venue as schedule_delivery_hub
                    for venue_id in dict.fromkeys(processed):
                        schedule_delivery_hub(bot, venue_id)
                deliver_notices(bot)
            except (pymysql.MySQLError, ValueError, RuntimeError):
                logger.exception("Delivery ingestion queue unavailable")
            if stop.wait(5):
                return

    stop = threading.Event()
    threading.Thread(target=run, daemon=True, name="delivery-ingest").start()
    logger.warning("Delivery ingestion READY: persistent queue; album quiet window %ss", QUIET_SECONDS)
    return stop
