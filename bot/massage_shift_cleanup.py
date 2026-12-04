"""Roll over massage attendance while preserving linked staff archive posts."""
from datetime import datetime
import logging

import pymysql
import requests
from telebot import apihelper

from db import get_conn
from duty_shift import current_shift_window
from massage_channel import CHANNEL_ID, VENUE_ID
from staff_archive import sync as sync_staff_archive

logger = logging.getLogger(__name__)
REQUEST_INTERVAL = 5
LOCK_NAME = "massage_shift_photo_cleanup"
ARCHIVE_LOCK_NAME = "venue_staff_archive"
POLICY_ID = 1


def ensure_tables():
    from massage_channel import ensure_tables as ensure_massage_tables

    ensure_massage_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS massage_shift_media (
                    message_id BIGINT PRIMARY KEY,
                    published_at DATETIME NOT NULL,
                    shift_start DATETIME NOT NULL,
                    status VARCHAR(24) NOT NULL DEFAULT 'retained',
                    replacement_message_id BIGINT NULL,
                    error VARCHAR(255) NULL,
                    INDEX idx_massage_shift_cleanup (shift_start, status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS massage_shift_cleanup_policy (
                    id TINYINT PRIMARY KEY,
                    next_request_at DATETIME NULL
                ) ENGINE=InnoDB
                """
            )
            cur.execute(
                "INSERT IGNORE INTO massage_shift_cleanup_policy(id) VALUES(%s)",
                (POLICY_ID,),
            )
            cur.execute(
                """
                SELECT msg_id, created_at
                FROM technician_photos
                WHERE venue_id = %s AND channel_id = %s AND msg_id > 0
                """,
                (VENUE_ID, CHANNEL_ID),
            )
            rows = cur.fetchall()
            if rows:
                cur.executemany(
                    """
                    INSERT IGNORE INTO massage_shift_media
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
            cur.execute(
                """
                SELECT COUNT(*) AS pending
                FROM massage_shift_media
                WHERE status IN ('reposting', 'repost_uncertain')
                """
            )
            pending = int(cur.fetchone()["pending"] or 0)
            if pending:
                logger.error(
                    "按摩档案照片重发结果待人工核实 count=%s",
                    pending,
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_photo(message):
    if str(message.chat.id) != CHANNEL_ID or not message.photo:
        return False

    published_at = datetime.fromtimestamp(message.date)
    shift_start = current_shift_window(published_at)[0]
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT IGNORE INTO massage_shift_media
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
        "DELETE FROM staff_rosters WHERE venue_id=%s AND source_id<>%s",
        (VENUE_ID, attendance["id"]),
    )
    cur.execute(
        "DELETE FROM attendance_daily WHERE venue_id=%s AND id<>%s",
        (VENUE_ID, attendance["id"]),
    )
    cur.execute(
        "DELETE FROM attendance_groups WHERE venue_id=%s AND duty_date<>%s",
        (VENUE_ID, attendance["duty_date"]),
    )
    cur.execute(
        """
        DELETE st
        FROM service_item_technicians st
        JOIN service_items si ON si.id=st.service_item_id
        WHERE si.venue_id=%s AND st.duty_date<>%s
        """,
        (VENUE_ID, attendance["duty_date"]),
    )


def start_current_shift(published_at, *, bot=None, now=None):
    shift_start, shift_end, _ = current_shift_window(published_at)
    if shift_start != current_shift_window(now or datetime.now())[0]:
        return False

    queued_count = 0
    has_attendance = False
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM massage_shift_cleanup_policy WHERE id=%s FOR UPDATE",
                (POLICY_ID,),
            )
            if not cur.fetchone():
                raise RuntimeError("Missing massage shift cleanup policy")
            cur.execute(
                "SELECT GET_LOCK(%s,15) AS acquired",
                (ARCHIVE_LOCK_NAME,),
            )
            archive_locked = bool(cur.fetchone()["acquired"])
            if not archive_locked:
                raise RuntimeError("Staff archive cleanup lock unavailable")
            try:
                cur.execute(
                    """
                    SELECT id,duty_date,duty_shift
                    FROM attendance_daily
                    WHERE venue_id=%s AND created_at >= %s AND created_at < %s
                    ORDER BY created_at DESC,id DESC
                    LIMIT 1 FOR UPDATE
                    """,
                    (VENUE_ID, shift_start, shift_end),
                )
                attendance = cur.fetchone()
                if not attendance:
                    return False
                cur.execute(
                    """
                    UPDATE massage_shift_media
                    SET status='queued',replacement_message_id=NULL,error=NULL
                    WHERE shift_start<%s AND status='retained'
                    """,
                    (shift_start,),
                )
                queued_count = cur.rowcount
                _delete_history(cur, attendance)
                conn.commit()
                has_attendance = True
                logger.info(
                    "名玺按摩出勤历史已清理 current=%s shift=%s queued_photos=%s",
                    attendance["duty_date"],
                    attendance["duty_shift"],
                    queued_count,
                )
            finally:
                cur.execute("SELECT RELEASE_LOCK(%s)", (ARCHIVE_LOCK_NAME,))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if has_attendance and bot is not None:
        _schedule_refresh_if_done(bot)
    return queued_count > 0


def _archive_post(cur, message_id):
    cur.execute(
        """
        SELECT post.staff_id,post.code,
               COALESCE(NULLIF(source.file_id,''),NULLIF(photo.file_id,'')) AS file_id
        FROM massage_channel_posts post
        LEFT JOIN technician_photos source
          ON source.venue_id=%s AND source.channel_id=post.channel_id
         AND source.msg_id=post.msg_id
        LEFT JOIN staff_photos photo
          ON photo.staff_id=post.staff_id AND photo.channel_id=post.channel_id
         AND photo.msg_id=post.msg_id
        WHERE post.channel_id=%s AND post.msg_id=%s
        ORDER BY source.id DESC,photo.id DESC
        LIMIT 1
        """,
        (VENUE_ID, CHANNEL_ID, message_id),
    )
    return cur.fetchone()


def _protected(cur, message_id):
    cur.execute(
        "SELECT msg_id FROM massage_channel_posts "
        "WHERE channel_id=%s AND msg_id=%s LIMIT 1",
        (CHANNEL_ID, message_id),
    )
    if cur.fetchone():
        return True
    cur.execute(
        "SELECT msg_id FROM massage_channel_state "
        "WHERE channel_id=%s AND state_key='directory' AND msg_id=%s LIMIT 1",
        (CHANNEL_ID, message_id),
    )
    if cur.fetchone():
        return True
    cur.execute(
        """
        SELECT msg_id FROM venue_photos
        WHERE channel_id=%s AND msg_id=%s LIMIT 1
        """,
        (CHANNEL_ID, message_id),
    )
    return bool(cur.fetchone())


def _finish(cur, row, status, error=None):
    cur.execute(
        """
        UPDATE massage_shift_media
        SET status=%s,error=%s WHERE message_id=%s
        """,
        (status, error, row["message_id"]),
    )


def _set_rate_limit(cur, delay):
    cur.execute(
        """
        UPDATE massage_shift_cleanup_policy
        SET next_request_at=DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND)
        WHERE id=%s
        """,
        (delay, POLICY_ID),
    )


def _retry_after(error):
    parameters = (error.result_json or {}).get("parameters") or {}
    value = parameters.get("retry_after")
    if value is not None:
        return int(value)
    return 30


def _schedule_refresh_if_done(bot):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1 FROM massage_shift_media
                WHERE status IN ('queued','reposted','directory_updated')
                LIMIT 1
                """
            )
            if cur.fetchone():
                return
        from massage_channel import schedule_photo_attendance_refresh

        schedule_photo_attendance_refresh(bot, datetime.now())
    finally:
        conn.close()


def _record_repost_result(conn, cur, row, archive, sent_message_id):
    cur.execute(
        """
        UPDATE massage_channel_posts
        SET msg_id=%s
        WHERE staff_id=%s AND channel_id=%s AND msg_id=%s
        """,
        (
            sent_message_id,
            archive["staff_id"],
            CHANNEL_ID,
            row["message_id"],
        ),
    )
    if cur.rowcount != 1:
        _finish(
            cur,
            row,
            "repost_uncertain",
            "Archive post changed during photo replacement",
        )
        conn.commit()
        logger.error(
            "按摩档案帖在重发期间已变化，保留原帖待核查 old=%s new=%s",
            row["message_id"],
            sent_message_id,
        )
        return False
    cur.execute(
        """
        UPDATE staff_photos photo
        JOIN staff_photo_sources source ON source.photo_id=photo.id
        JOIN technician_photos technician ON technician.id=source.source_id
        SET photo.channel_id=%s,photo.msg_id=%s
        WHERE technician.venue_id=%s AND technician.channel_id=%s
          AND technician.msg_id=%s
        """,
        (
            CHANNEL_ID,
            sent_message_id,
            VENUE_ID,
            CHANNEL_ID,
            row["message_id"],
        ),
    )
    cur.execute(
        """
        UPDATE massage_shift_media
        SET status='reposted',replacement_message_id=%s,error=NULL
        WHERE message_id=%s
        """,
        (sent_message_id, row["message_id"]),
    )
    conn.commit()
    logger.info(
        "按摩档案照片已重发 old=%s replacement=%s",
        row["message_id"],
        sent_message_id,
    )
    return True


def _repost_archive_post(bot, conn, cur, row, archive):
    if not archive or not archive.get("file_id"):
        _finish(cur, row, "failed", "Archive photo file_id unavailable")
        conn.commit()
        logger.error(
            "按摩档案照片缺少可重发文件，保留原帖 msg=%s",
            row["message_id"],
        )
        _schedule_refresh_if_done(bot)
        return True

    from massage_channel import _staff_markup, staff_caption

    cur.execute(
        """
        UPDATE massage_shift_media SET status='reposting',error=NULL
        WHERE message_id=%s
        """,
        (row["message_id"],),
    )
    _set_rate_limit(cur, REQUEST_INTERVAL)
    conn.commit()
    try:
        sent = bot.send_photo(
            int(CHANNEL_ID),
            archive["file_id"],
            caption=staff_caption(archive["staff_id"], archive["code"]),
            parse_mode="HTML",
            reply_markup=_staff_markup(archive["staff_id"], archive["code"]),
            disable_notification=True,
            timeout=20,
        )
        sent_message_id = getattr(sent, "message_id", None)
        if not sent_message_id:
            raise ValueError("Telegram did not return the replacement message ID")
    except apihelper.ApiTelegramException as error:
        if error.error_code == 429:
            delay = max(REQUEST_INTERVAL, _retry_after(error) + 1)
            _finish(cur, row, "queued", f"Telegram retry after {delay}s")
            _set_rate_limit(cur, delay)
            conn.commit()
            logger.warning(
                "按摩档案照片重发限流 msg=%s wait=%s",
                row["message_id"],
                delay,
            )
            return True
        if error.error_code >= 500:
            _finish(cur, row, "repost_uncertain", f"Telegram error {error.error_code}")
            conn.commit()
            logger.error(
                "按摩档案照片重发结果不确定，保留原帖 msg=%s error=%s",
                row["message_id"],
                error.error_code,
            )
            return True
        _finish(cur, row, "failed", f"Telegram error {error.error_code}")
        conn.commit()
        logger.error(
            "按摩档案照片重发失败，保留原帖 msg=%s error=%s",
            row["message_id"],
            error.error_code,
        )
        _schedule_refresh_if_done(bot)
        return True
    except (requests.RequestException, ValueError):
        _finish(cur, row, "repost_uncertain", "Telegram send result unknown")
        conn.commit()
        logger.exception(
            "按摩档案照片重发结果不确定，保留原帖且不自动重复发送 msg=%s",
            row["message_id"],
        )
        return True

    return _record_repost_result(conn, cur, row, archive, sent_message_id)


def _delete_photo_references(message_id, replacement_message_id=None):
    conn = get_conn()
    archive_locked = False
    cur = None
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT GET_LOCK(%s,15) AS acquired",
            (ARCHIVE_LOCK_NAME,),
        )
        archive_locked = bool(cur.fetchone()["acquired"])
        if not archive_locked:
            raise RuntimeError("Staff archive cleanup lock unavailable")
        cur.execute(
            """
            SELECT id FROM technician_photos
            WHERE venue_id=%s AND channel_id=%s AND msg_id=%s
            FOR UPDATE
            """,
            (VENUE_ID, CHANNEL_ID, message_id),
        )
        photo_ids = [row["id"] for row in cur.fetchall()]
        if photo_ids:
            placeholders = ",".join(["%s"] * len(photo_ids))
            cur.execute(
                f"""
                SELECT DISTINCT photo_id,staff_id
                FROM staff_photo_sources
                WHERE source_id IN ({placeholders})
                """,
                tuple(photo_ids),
            )
            photo_sources = cur.fetchall()
            cur.execute(
                f"DELETE FROM staff_photo_sources WHERE source_id IN ({placeholders})",
                tuple(photo_ids),
            )
            for source in photo_sources:
                photo_id = source["photo_id"]
                staff_id = source["staff_id"]
                copied_post = None
                if replacement_message_id:
                    cur.execute(
                        """
                        SELECT msg_id FROM massage_channel_posts
                        WHERE staff_id=%s AND channel_id=%s AND msg_id=%s
                        LIMIT 1
                        """,
                        (staff_id, CHANNEL_ID, replacement_message_id),
                    )
                    copied_post = cur.fetchone()
                if copied_post:
                    cur.execute(
                        """
                        UPDATE staff_photos
                        SET channel_id=%s,msg_id=%s
                        WHERE id=%s
                        """,
                        (CHANNEL_ID, replacement_message_id, photo_id),
                    )
                    continue

                cur.execute(
                    """
                    SELECT t.channel_id,t.msg_id
                    FROM staff_photo_sources source
                    JOIN technician_photos t ON t.id=source.source_id
                    WHERE source.photo_id=%s
                    ORDER BY t.created_at DESC,t.id DESC
                    LIMIT 1
                    """,
                    (photo_id,),
                )
                remaining_source = cur.fetchone()
                if remaining_source:
                    cur.execute(
                        """
                        SELECT MIN(t.created_at) AS first_seen,
                               MAX(t.created_at) AS last_seen
                        FROM staff_photo_sources source
                        JOIN technician_photos t ON t.id=source.source_id
                        WHERE source.photo_id=%s
                        """,
                        (photo_id,),
                    )
                    dates = cur.fetchone()
                    cur.execute(
                        """
                        UPDATE staff_photos
                        SET channel_id=%s,msg_id=%s,first_seen=%s,last_seen=%s
                        WHERE id=%s
                        """,
                        (
                            remaining_source["channel_id"],
                            remaining_source["msg_id"],
                            dates["first_seen"],
                            dates["last_seen"],
                            photo_id,
                        ),
                    )
                else:
                    cur.execute(
                        """
                        DELETE photo
                        FROM staff_photos photo
                        LEFT JOIN staff_photo_sources source
                          ON source.photo_id=photo.id
                        WHERE photo.id=%s AND source.photo_id IS NULL
                        """,
                        (photo_id,),
                    )
            cur.execute(
                f"DELETE FROM technician_photos WHERE id IN ({placeholders})",
                tuple(photo_ids),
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


def _delete_old_message(bot, conn, cur, row):
    _set_rate_limit(cur, REQUEST_INTERVAL)
    conn.commit()
    try:
        deleted = bot.delete_message(
            int(CHANNEL_ID),
            row["message_id"],
            timeout=20,
        )
        if deleted is not True:
            raise ValueError("Telegram did not confirm massage photo deletion")
    except apihelper.ApiTelegramException as error:
        description = (error.description or "").lower()
        if error.error_code == 400 and "message to delete not found" in description:
            pass
        elif error.error_code == 429:
            delay = max(REQUEST_INTERVAL, _retry_after(error) + 1)
            _set_rate_limit(cur, delay)
            conn.commit()
            logger.warning(
                "按摩旧班照片删除限流 msg=%s wait=%s",
                row["message_id"],
                delay,
            )
            return True
        elif error.error_code >= 500:
            logger.error(
                "按摩旧班照片删除结果不确定，保留队列重试 msg=%s error=%s",
                row["message_id"],
                error.error_code,
            )
            return True
        else:
            _finish(cur, row, "failed", f"Telegram error {error.error_code}")
            conn.commit()
            logger.error(
                "按摩旧班照片删除失败，需人工检查 msg=%s error=%s",
                row["message_id"],
                error.error_code,
            )
            _schedule_refresh_if_done(bot)
            return True
    except (requests.RequestException, ValueError):
        logger.exception(
            "按摩旧班照片删除结果不确定，稍后核实重试 msg=%s",
            row["message_id"],
        )
        return True

    replacement_id = row.get("replacement_message_id")
    _delete_photo_references(row["message_id"], replacement_id)
    _finish(cur, row, "deleted")
    conn.commit()
    logger.info(
        "已删除名玺按摩上班次出勤照片 msg=%s",
        row["message_id"],
    )
    _schedule_refresh_if_done(bot)
    return True


def run_once(bot):
    conn = get_conn()
    locked = False
    cur = None
    try:
        cur = conn.cursor()
        cur.execute("SELECT GET_LOCK(%s,0) AS acquired", (LOCK_NAME,))
        locked = bool(cur.fetchone()["acquired"])
        if not locked:
            return False
        cur.execute(
            """
            UPDATE massage_shift_media media
            JOIN technician_photos photo
              ON photo.venue_id=%s AND photo.channel_id=%s
             AND photo.msg_id=media.message_id AND photo.status='matched'
            JOIN staff_slots slot ON slot.venue_id=photo.venue_id
                                 AND slot.code=photo.technician_code
            JOIN massage_channel_posts post ON post.staff_id=slot.staff_id
                                           AND post.channel_id=photo.channel_id
            SET media.status='queued',media.error=NULL
            WHERE media.status='review_required'
            """,
            (VENUE_ID, CHANNEL_ID),
        )
        conn.commit()
        cur.execute(
            """
            SELECT message_id,shift_start,status,replacement_message_id
            FROM massage_shift_media
            WHERE status IN ('queued','reposted','directory_updated')
            ORDER BY published_at,message_id
            LIMIT 1
            """
        )
        row = cur.fetchone()
        if not row:
            return False
        if _protected(cur, row["message_id"]):
            _finish(cur, row, "protected")
            conn.commit()
            _schedule_refresh_if_done(bot)
            return False
        cur.execute(
            """
            SELECT next_request_at IS NULL
                OR next_request_at<=UTC_TIMESTAMP() AS ready
            FROM massage_shift_cleanup_policy WHERE id=%s
            """,
            (POLICY_ID,),
        )
        if not cur.fetchone()["ready"]:
            return False

        if row["status"] == "reposted":
            from massage_channel import refresh_directory

            _set_rate_limit(cur, REQUEST_INTERVAL)
            conn.commit()
            try:
                refresh_directory(bot)
            except apihelper.ApiTelegramException as error:
                _set_rate_limit(cur, REQUEST_INTERVAL)
                if error.error_code == 429:
                    _set_rate_limit(cur, max(REQUEST_INTERVAL, _retry_after(error) + 1))
                    conn.commit()
                    logger.warning(
                        "按摩档案目录更新限流，保留原帖等待重试 msg=%s",
                        row["message_id"],
                    )
                    return True
                if error.error_code >= 500:
                    conn.commit()
                    logger.exception(
                        "按摩档案目录更新结果不确定，保留原帖等待重试 msg=%s",
                        row["message_id"],
                    )
                    return True
                _finish(
                    cur,
                    row,
                    "failed",
                    f"Directory update failed: Telegram error {error.error_code}",
                )
                conn.commit()
                logger.error(
                    "按摩档案目录更新失败，保留原帖待人工处理 msg=%s error=%s",
                    row["message_id"],
                    error.error_code,
                )
                return True
            except requests.RequestException:
                _set_rate_limit(cur, REQUEST_INTERVAL)
                conn.commit()
                logger.exception(
                    "按摩档案目录更新未确认，保留原帖等待重试 msg=%s",
                    row["message_id"],
                )
                return True
            except ValueError as error:
                _finish(cur, row, "failed", str(error)[:255])
                conn.commit()
                logger.error(
                    "按摩档案目录无法更新，保留原帖待人工处理 msg=%s error=%s",
                    row["message_id"],
                    error,
                )
                return True
            _finish(cur, row, "directory_updated")
            _set_rate_limit(cur, REQUEST_INTERVAL)
            conn.commit()
            return True

        if row["status"] == "queued":
            cur.execute(
                """
                SELECT photo.status,
                       EXISTS(
                           SELECT 1 FROM staff_slots slot
                           JOIN massage_channel_posts post ON post.staff_id=slot.staff_id
                                                        AND post.channel_id=photo.channel_id
                           WHERE slot.venue_id=photo.venue_id
                             AND slot.code=photo.technician_code
                       ) AS has_archive
                FROM technician_photos photo
                WHERE photo.venue_id=%s AND photo.channel_id=%s AND photo.msg_id=%s
                """,
                (VENUE_ID, CHANNEL_ID, row["message_id"]),
            )
            photo = cur.fetchone()
            if not photo or photo["status"] != "matched" or not photo["has_archive"]:
                _finish(cur, row, "review_required", "Photo or staff archive not confirmed")
                conn.commit()
                logger.warning(
                    "按摩旧照片或人员档案未确认，保留待核对 msg=%s",
                    row["message_id"],
                )
                _schedule_refresh_if_done(bot)
                return False
            sync_staff_archive()
            archive = _archive_post(cur, row["message_id"])
            if archive:
                return _repost_archive_post(bot, conn, cur, row, archive)
        else:
            archive = None
        if archive:
            return _repost_archive_post(bot, conn, cur, row, archive)
        return _delete_old_message(bot, conn, cur, row)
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
