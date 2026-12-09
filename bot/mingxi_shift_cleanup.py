"""Delete the previous Mingxi shift's channel photos after a new roster starts."""
from datetime import datetime, timedelta
import logging
import threading
import time

import pymysql
import requests
from telebot import apihelper

from db import get_conn
from duty_shift import current_shift_window
from mingxi_channel_album import MINGXI_CHANNEL_ID, PLATE_VENUE_ID

logger = logging.getLogger(__name__)
REQUEST_INTERVAL = 5
LOCK_NAME = "mingxi_shift_photo_cleanup"
ARCHIVE_LOCK_NAME = "venue_staff_archive"
POLICY_ID = 1


def ensure_tables():
    from mingxi_channel_album import ensure_tables as ensure_album_tables

    ensure_album_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS mingxi_shift_media (
                    message_id BIGINT PRIMARY KEY,
                    published_at DATETIME NOT NULL,
                    shift_start DATETIME NOT NULL,
                    status VARCHAR(16) NOT NULL DEFAULT 'retained',
                    error VARCHAR(255) NULL,
                    INDEX idx_mingxi_shift_cleanup (shift_start, status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS mingxi_shift_cleanup_policy (
                    id TINYINT PRIMARY KEY,
                    next_request_at DATETIME NULL
                ) ENGINE=InnoDB
                """
            )
            cur.execute(
                "INSERT IGNORE INTO mingxi_shift_cleanup_policy(id) VALUES(%s)",
                (POLICY_ID,),
            )
            cur.execute(
                """
                SELECT msg_id, created_at
                FROM technician_photos
                WHERE venue_id = %s AND channel_id = %s AND msg_id > 0
                """,
                (PLATE_VENUE_ID, MINGXI_CHANNEL_ID),
            )
            rows = cur.fetchall()
            if rows:
                cur.executemany(
                    """
                    INSERT IGNORE INTO mingxi_shift_media
                        (message_id, published_at, shift_start, status)
                    VALUES (%s, %s, %s, 'retained')
                    """,
                    [
                        (
                            row["msg_id"],
                            row["created_at"],
                            current_shift_window(row["created_at"])[0],
                        )
                        for row in rows
                        if row["created_at"] is not None
                    ],
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_photo(message):
    if str(message.chat.id) != MINGXI_CHANNEL_ID or not message.photo:
        return False

    published_at = datetime.fromtimestamp(message.date)
    shift_start = current_shift_window(published_at)[0]
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT IGNORE INTO mingxi_shift_media
                    (message_id, published_at, shift_start, status)
                VALUES (%s, %s, %s, 'retained')
                """,
                (message.message_id, published_at, shift_start),
            )
        conn.commit()
        return True
    except pymysql.MySQLError:
        conn.rollback()
        raise
    finally:
        conn.close()


def _delete_history(cur, attendance):
    cur.execute(
        """
        DELETE FROM staff_rosters
        WHERE venue_id = %s AND source_id <> %s
        """,
        (PLATE_VENUE_ID, attendance["id"]),
    )
    cur.execute(
        """
        DELETE FROM attendance_daily
        WHERE venue_id = %s AND id <> %s
        """,
        (PLATE_VENUE_ID, attendance["id"]),
    )
    cur.execute(
        """
        DELETE FROM attendance_groups
        WHERE venue_id = %s AND duty_date <> %s
        """,
        (PLATE_VENUE_ID, attendance["duty_date"]),
    )
    cur.execute(
        """
        DELETE st
        FROM service_item_technicians st
        JOIN service_items si ON si.id = st.service_item_id
        WHERE si.venue_id = %s AND st.duty_date <> %s
        """,
        (PLATE_VENUE_ID, attendance["duty_date"]),
    )
    cur.execute(
        """
        SELECT 1
        FROM attendance_groups
        WHERE venue_id = %s AND duty_date = %s AND group_type = 'service'
        LIMIT 1
        """,
        (PLATE_VENUE_ID, attendance["duty_date"]),
    )
    if not cur.fetchone():
        cur.execute(
            """
            DELETE st
            FROM service_item_technicians st
            JOIN service_items si ON si.id = st.service_item_id
            WHERE si.venue_id = %s AND st.duty_date = %s
            """,
            (PLATE_VENUE_ID, attendance["duty_date"]),
        )


def start_current_shift(published_at, *, bot=None, now=None):
    """Keep the current roster and queue all photos from the immediately prior shift."""
    shift_start, shift_end, shift = current_shift_window(published_at)
    active_start = current_shift_window(now or datetime.now())[0]
    if shift_start != active_start:
        return False

    queued_count = 0
    previous_shift_start = shift_start - timedelta(hours=12)
    has_attendance = False
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id
                FROM mingxi_shift_cleanup_policy
                WHERE id = %s
                FOR UPDATE
                """,
                (POLICY_ID,),
            )
            if not cur.fetchone():
                raise RuntimeError("Missing Mingxi shift cleanup policy")
            cur.execute(
                "SELECT GET_LOCK(%s, 15) AS acquired",
                (ARCHIVE_LOCK_NAME,),
            )
            archive_locked = bool(cur.fetchone()["acquired"])
            if not archive_locked:
                raise RuntimeError("Staff archive cleanup lock unavailable")
            try:
                cur.execute(
                    """
                    SELECT id, duty_date, duty_shift
                    FROM attendance_daily
                    WHERE venue_id = %s AND duty_date = %s AND duty_shift = %s
                      AND created_at >= %s AND created_at < %s
                    ORDER BY created_at DESC, id DESC
                    LIMIT 1 FOR UPDATE
                    """,
                    (PLATE_VENUE_ID, shift_start.date(), shift, shift_start, shift_end),
                )
                attendance = cur.fetchone()
                if not attendance:
                    return False

                cur.execute(
                    """
                    UPDATE mingxi_shift_media
                    SET status = 'queued', error = NULL
                    WHERE shift_start = %s AND status = 'retained'
                    """,
                    (previous_shift_start,),
                )
                queued_count = cur.rowcount
                has_attendance = True
                _delete_history(cur, attendance)
                conn.commit()
                logger.info(
                    "名玺出勤历史已清理 current=%s shift=%s queued_photos=%s",
                    attendance["duty_date"],
                    attendance["duty_shift"],
                    queued_count,
                )
            finally:
                cur.execute(
                    "SELECT RELEASE_LOCK(%s)",
                    (ARCHIVE_LOCK_NAME,),
                )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if has_attendance and bot is not None:
        _schedule_refresh_if_done(bot, previous_shift_start)
    return queued_count > 0


def _finish(cur, row, status, error=None):
    cur.execute(
        """
        UPDATE mingxi_shift_media
        SET status = %s, error = %s
        WHERE message_id = %s
        """,
        (status, error, row["message_id"]),
    )


def _protected(cur, message_id):
    cur.execute(
        """
        SELECT msg_id
        FROM venue_photos
        WHERE channel_id = %s AND msg_id = %s
        LIMIT 1
        """,
        (MINGXI_CHANNEL_ID, message_id),
    )
    return bool(cur.fetchone())


def _delete_photo_references(message_id):
    conn = get_conn()
    archive_locked = False
    cur = None
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT GET_LOCK(%s, 15) AS acquired",
            (ARCHIVE_LOCK_NAME,),
        )
        archive_locked = bool(cur.fetchone()["acquired"])
        if not archive_locked:
            raise RuntimeError("Staff archive cleanup lock unavailable")

        cur.execute(
            """
            SELECT id
            FROM technician_photos
            WHERE venue_id = %s AND channel_id = %s AND msg_id = %s
            FOR UPDATE
            """,
            (PLATE_VENUE_ID, MINGXI_CHANNEL_ID, message_id),
        )
        photo_ids = [row["id"] for row in cur.fetchall()]
        if photo_ids:
            placeholders = ",".join(["%s"] * len(photo_ids))
            cur.execute(
                f"""
                SELECT DISTINCT photo_id
                FROM staff_photo_sources
                WHERE source_id IN ({placeholders})
                """,
                tuple(photo_ids),
            )
            staff_photo_ids = [row["photo_id"] for row in cur.fetchall()]
            cur.execute(
                f"DELETE FROM staff_photo_sources WHERE source_id IN ({placeholders})",
                tuple(photo_ids),
            )
            for staff_photo_id in staff_photo_ids:
                cur.execute(
                    """
                    SELECT t.channel_id, t.msg_id
                    FROM staff_photo_sources source
                    JOIN technician_photos t ON t.id = source.source_id
                    WHERE source.photo_id = %s
                    ORDER BY t.created_at DESC, t.id DESC
                    LIMIT 1
                    """,
                    (staff_photo_id,),
                )
                remaining_source = cur.fetchone()
                if remaining_source:
                    cur.execute(
                        """
                        SELECT MIN(t.created_at) AS first_seen,
                               MAX(t.created_at) AS last_seen
                        FROM staff_photo_sources source
                        JOIN technician_photos t ON t.id = source.source_id
                        WHERE source.photo_id = %s
                        """,
                        (staff_photo_id,),
                    )
                    photo_dates = cur.fetchone()
                    cur.execute(
                        """
                        UPDATE staff_photos
                        SET channel_id = %s, msg_id = %s,
                            first_seen = %s, last_seen = %s
                        WHERE id = %s
                        """,
                        (
                            remaining_source["channel_id"],
                            remaining_source["msg_id"],
                            photo_dates["first_seen"],
                            photo_dates["last_seen"],
                            staff_photo_id,
                        ),
                    )
                cur.execute(
                    """
                    DELETE photo
                    FROM staff_photos photo
                    LEFT JOIN staff_photo_sources source
                        ON source.photo_id = photo.id
                    WHERE photo.id = %s AND source.photo_id IS NULL
                    """,
                    (staff_photo_id,),
                )
            cur.execute(
                f"DELETE FROM technician_photos WHERE id IN ({placeholders})",
                tuple(photo_ids),
            )

        cur.execute(
            """
            DELETE FROM mingxi_channel_album
            WHERE channel_id = %s AND msg_id = %s
            """,
            (MINGXI_CHANNEL_ID, message_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            if archive_locked and cur is not None:
                cur.execute("SELECT RELEASE_LOCK(%s)", (ARCHIVE_LOCK_NAME,))
        finally:
            try:
                if cur is not None:
                    cur.close()
            finally:
                conn.close()


def _schedule_refresh_if_done(bot, shift_start):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1
                FROM mingxi_shift_media
                WHERE shift_start = %s AND status = 'queued'
                LIMIT 1
                """,
                (shift_start,),
            )
            if cur.fetchone():
                return
        from mingxi_complete_attendance import schedule_hub_refresh_after_album

        schedule_hub_refresh_after_album(
            bot,
            MINGXI_CHANNEL_ID,
        )
    finally:
        conn.close()


def run_once(bot):
    conn = get_conn()
    locked = False
    cur = None
    try:
        cur = conn.cursor()
        cur.execute("SELECT GET_LOCK(%s, 0) AS acquired", (LOCK_NAME,))
        locked = bool(cur.fetchone()["acquired"])
        if not locked:
            return False
        cur.execute(
            """
            SELECT message_id, shift_start
            FROM mingxi_shift_media
            WHERE status = 'queued'
            ORDER BY published_at, message_id
            LIMIT 1
            """
        )
        row = cur.fetchone()
        if not row:
            return False
        if _protected(cur, row["message_id"]):
            _finish(cur, row, "protected")
            conn.commit()
            _schedule_refresh_if_done(bot, row["shift_start"])
            return False
        cur.execute(
            """
            SELECT next_request_at IS NULL
                OR next_request_at <= UTC_TIMESTAMP() AS ready
            FROM mingxi_shift_cleanup_policy
            WHERE id = %s
            """,
            (POLICY_ID,),
        )
        if not cur.fetchone()["ready"]:
            return False
        cur.execute(
            """
            UPDATE mingxi_shift_cleanup_policy
            SET next_request_at = DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s SECOND)
            WHERE id = %s
            """,
            (REQUEST_INTERVAL, POLICY_ID),
        )
        conn.commit()
        try:
            deleted = bot.delete_message(
                int(MINGXI_CHANNEL_ID),
                row["message_id"],
                timeout=20,
            )
            if deleted is not True:
                raise ValueError("Telegram did not confirm Mingxi photo deletion")
        except apihelper.ApiTelegramException as error:
            description = error.description.lower()
            if error.error_code == 400 and "message to delete not found" in description:
                pass
            elif error.error_code == 429:
                delay = max(
                    REQUEST_INTERVAL,
                    int(
                        error.result_json.get("parameters", {}).get(
                            "retry_after", 30
                        )
                    )
                    + 1,
                )
                cur.execute(
                    """
                    UPDATE mingxi_shift_cleanup_policy
                    SET next_request_at = DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s SECOND)
                    WHERE id = %s
                    """,
                    (delay, POLICY_ID),
                )
                conn.commit()
                logger.warning(
                    "名玺旧班照片删除限流 msg=%s wait=%s",
                    row["message_id"],
                    delay,
                )
                return True
            elif error.error_code >= 500:
                logger.error(
                    "名玺旧班照片删除结果不确定，保留队列重试 msg=%s error=%s",
                    row["message_id"],
                    error.error_code,
                )
                return True
            else:
                _finish(cur, row, "failed", f"Telegram error {error.error_code}")
                conn.commit()
                logger.error(
                    "名玺旧班照片删除失败，需人工检查 msg=%s error=%s",
                    row["message_id"],
                    error.error_code,
                )
                _schedule_refresh_if_done(bot, row["shift_start"])
                return True
        except (requests.RequestException, ValueError):
            logger.exception(
                "名玺旧班照片删除结果未确认，稍后核实重试 msg=%s",
                row["message_id"],
            )
            return True

        _delete_photo_references(row["message_id"])
        _finish(cur, row, "deleted")
        conn.commit()
        logger.info("已删除名玺上班次出勤照片 msg=%s", row["message_id"])
        _schedule_refresh_if_done(bot, row["shift_start"])
        return True
    finally:
        try:
            if locked and cur is not None:
                cur.execute("SELECT RELEASE_LOCK(%s)", (LOCK_NAME,))
        finally:
            try:
                if cur is not None:
                    cur.close()
            finally:
                conn.close()


def start_worker(bot):
    ensure_tables()
    from massage_shift_cleanup import (
        ensure_tables as ensure_massage_tables,
        run_once as run_massage_once,
    )

    ensure_massage_tables()

    def run():
        while True:
            for cleanup_worker, label in (
                (run_once, "名玺会所"),
                (run_massage_once, "名玺按摩"),
            ):
                try:
                    if cleanup_worker(bot):
                        time.sleep(REQUEST_INTERVAL)
                except (pymysql.MySQLError, RuntimeError, ValueError):
                    logger.exception(
                        "%s上班次照片清理失败，保留队列稍后处理",
                        label,
                    )
            time.sleep(REQUEST_INTERVAL)

    thread = threading.Thread(
        target=run,
        name="mingxi-shift-photo-cleanup",
        daemon=True,
    )
    thread.start()
    return thread
