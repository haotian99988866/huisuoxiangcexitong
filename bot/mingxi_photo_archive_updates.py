"""Queue archive captions for newly received Mingxi staff photos."""
import asyncio
import logging
import threading
import time
from types import SimpleNamespace

import pymysql
import requests
from telebot import apihelper
from telethon import errors

from db import get_conn
from mingxi_channel_album import MINGXI_CHANNEL_ID
from scripts import mingxi_update_archive

logger = logging.getLogger(__name__)


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS mingxi_photo_archive_updates (
                message_id BIGINT PRIMARY KEY,
                status VARCHAR(16) NOT NULL,
                due_at DATETIME NOT NULL,
                error VARCHAR(255) NULL,
                INDEX pending (status,due_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS mingxi_photo_archive_update_policy (
                id TINYINT PRIMARY KEY,
                next_request_at DATETIME NULL
            ) ENGINE=InnoDB""")
            cur.execute("INSERT IGNORE INTO mingxi_photo_archive_update_policy(id) VALUES(1)")
        conn.commit()
    finally:
        conn.close()


def enqueue(message, result):
    if str(message.chat.id) != MINGXI_CHANNEL_ID or result.get("skipped"):
        return
    album = bool(getattr(message, "media_group_id", None))
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT IGNORE INTO mingxi_photo_archive_updates
                (message_id,status,due_at,error)
                VALUES (%s,%s,DATE_ADD(UTC_TIMESTAMP(),INTERVAL 30 SECOND),%s)""",
                (message.message_id, "review" if album else "queued",
                 "Media group requires manual review" if album else None))
        conn.commit()
        if album:
            logger.warning("Mingxi photo album %s requires manual archive review", message.message_id)
    finally:
        conn.close()


def claim():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT q.message_id AS msg_id,t.technician_code AS code,
                    s.staff_id,m.price_tags_json,1 AS exact_photo
                FROM mingxi_photo_archive_updates q
                JOIN technician_photos t ON t.channel_id=%s AND t.msg_id=q.message_id
                    AND t.venue_id=2 AND t.status='matched'
                JOIN staff_photo_sources src ON src.source_id=t.id
                JOIN staff_slots s ON s.venue_id=2 AND s.code=t.technician_code
                    AND s.staff_id=src.staff_id
                JOIN staff_members m ON m.id=s.staff_id AND m.ended_at IS NULL
                    AND m.deleted_at IS NULL AND m.blocked=0
                JOIN mingxi_shift_media shift_media ON shift_media.message_id=q.message_id
                    AND shift_media.status='retained'
                JOIN mingxi_photo_archive_update_policy policy ON policy.id=1
                WHERE q.status='queued' AND q.due_at<=UTC_TIMESTAMP()
                    AND (policy.next_request_at IS NULL OR policy.next_request_at<=UTC_TIMESTAMP())
                ORDER BY q.due_at,q.message_id LIMIT 1 FOR UPDATE""", (MINGXI_CHANNEL_ID,))
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE mingxi_photo_archive_updates SET status='sending' WHERE message_id=%s",
                            (row["msg_id"],))
                cur.execute("""UPDATE mingxi_photo_archive_update_policy
                    SET next_request_at=DATE_ADD(UTC_TIMESTAMP(),INTERVAL 5 SECOND) WHERE id=1""")
        conn.commit()
        return row
    finally:
        conn.close()


def finish(message_id, status, error=None, delay=0):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE mingxi_photo_archive_updates SET status=%s,error=%s,
                due_at=DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND) WHERE message_id=%s""",
                (status, error, delay, message_id))
            if delay:
                cur.execute("""UPDATE mingxi_photo_archive_update_policy SET
                    next_request_at=DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND) WHERE id=1""",
                    (delay,))
        conn.commit()
    finally:
        conn.close()


def deliver(bot, row):
    args = SimpleNamespace(after=0, limit=1, apply=True, all=False)
    try:
        failures = asyncio.run(mingxi_update_archive.main_async(args, bot=bot, rows=[row]))
    except mingxi_update_archive.ArchiveUpdateBusy:
        finish(row["msg_id"], "queued", "Archive update is busy", 30)
        logger.warning("Mingxi archive updater busy; deferring message %s", row["msg_id"])
    except apihelper.ApiTelegramException as error:
        retry = (error.result_json.get("parameters") or {}).get("retry_after")
        if error.error_code == 429 and type(retry) is int and retry > 0:
            finish(row["msg_id"], "queued", "Telegram rate limit", retry + 1)
            logger.warning("Mingxi archive update rate limited for %s seconds", retry)
            return
        finish(row["msg_id"], "review", f"Telegram error {error.error_code}")
        logger.exception("Mingxi archive update failed for %s", row["msg_id"])
    except errors.FloodWaitError as error:
        finish(row["msg_id"], "queued", "Telegram reader rate limit", error.seconds + 1)
        logger.warning("Mingxi archive reader rate limited for %s seconds", error.seconds)
    except (requests.RequestException, OSError, errors.RPCError, RuntimeError,
            ValueError, apihelper.ApiException):
        finish(row["msg_id"], "review", "Update failed or outcome unknown; inspect before retrying")
        logger.exception("Mingxi archive update requires review for %s", row["msg_id"])
    else:
        finish(row["msg_id"], "review" if failures else "sent",
               "Photo requires manual review" if failures else None)


def worker(bot):
    while True:
        try:
            row = claim()
            if row:
                deliver(bot, row)
        except pymysql.MySQLError:
            logger.exception("Mingxi archive update queue unavailable")
        time.sleep(5)


def start_worker(bot):
    ensure_tables()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE mingxi_photo_archive_updates SET status='review',
                error='Interrupted during update; inspect before retrying' WHERE status='sending'""")
        conn.commit()
    finally:
        conn.close()
    threading.Thread(target=worker, args=(bot,), daemon=True, name="mingxi-photo-archive").start()
    logger.warning("Mingxi photo archive updates READY")
