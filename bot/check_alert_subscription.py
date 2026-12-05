"""Opt-in check notice reminders with a durable per-recipient outbox."""
import json
import logging
import threading
import time
from datetime import timedelta, timezone

from telebot import apihelper, types

from announcements import reading_text
from db import get_conn


logger = logging.getLogger(__name__)
APP_URL = "https://app.haotianzhushou.com"
INTERVAL = 5


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS check_alert_subscriptions (
                user_id BIGINT PRIMARY KEY, active TINYINT(1) NOT NULL DEFAULT 1,
                start_id BIGINT NOT NULL, subscribed_at DATETIME(6) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS check_alert_deliveries (
                id BIGINT AUTO_INCREMENT PRIMARY KEY, user_id BIGINT NOT NULL,
                alert_id BIGINT NOT NULL, status VARCHAR(16) NOT NULL DEFAULT 'queued',
                error VARCHAR(255) NULL, result_id BIGINT NULL, retry_at DATETIME(6) NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE KEY alert_recipient (user_id,alert_id),
                INDEX alert_pending (status,retry_at,id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS check_alert_delivery_limits (
                id TINYINT PRIMARY KEY, not_before DATETIME(6) NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("INSERT IGNORE INTO check_alert_delivery_limits(id) VALUES(1)")
        conn.commit()
    finally:
        conn.close()


def unsubscribe(user_id):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE check_alert_subscriptions SET active=0 WHERE user_id=%s", (user_id,))
            cur.execute("UPDATE check_alert_deliveries SET status='skipped',error='Unsubscribed'"
                        " WHERE user_id=%s AND status='queued'", (user_id,))
        conn.commit()
    finally:
        conn.close()


def enqueue():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT IGNORE INTO check_alert_deliveries(user_id,alert_id)
                SELECT s.user_id,a.id FROM check_alert_subscriptions s
                JOIN check_alerts a ON a.id>s.start_id AND a.enabled=1 AND a.published_at>s.subscribed_at
                WHERE s.active=1 AND NOT EXISTS (
                    SELECT 1 FROM check_alert_deliveries d WHERE d.user_id=s.user_id AND d.alert_id=a.id)
                ORDER BY a.id,s.user_id LIMIT 100""")
        conn.commit()
    finally:
        conn.close()


def claim():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT not_before IS NULL OR not_before<=UTC_TIMESTAMP(6) AS ready"
                        " FROM check_alert_delivery_limits WHERE id=1 FOR UPDATE")
            if not cur.fetchone()["ready"]:
                conn.commit()
                return None
            cur.execute("SELECT id FROM check_alert_deliveries WHERE status='queued'"
                        " AND (retry_at IS NULL OR retry_at<=UTC_TIMESTAMP(6)) ORDER BY id LIMIT 1 FOR UPDATE")
            row = cur.fetchone()
            if not row:
                conn.commit()
                return None
            cur.execute("""SELECT d.id,d.user_id,a.id AS alert_id,a.body,a.media,a.published_at
                FROM check_alert_deliveries d
                JOIN check_alert_subscriptions s ON s.user_id=d.user_id AND s.active=1
                JOIN check_alerts a ON a.id=d.alert_id AND a.enabled=1 AND a.id>s.start_id
                    AND a.published_at>s.subscribed_at
                WHERE d.id=%s""", (row["id"],))
            result = cur.fetchone()
            if result:
                cur.execute("UPDATE check_alert_deliveries SET status='sending' WHERE id=%s", (row["id"],))
                cur.execute("UPDATE check_alert_delivery_limits SET not_before="
                            "DATE_ADD(UTC_TIMESTAMP(6),INTERVAL %s SECOND) WHERE id=1", (INTERVAL,))
            else:
                cur.execute("UPDATE check_alert_deliveries SET status='skipped',error='Subscription or notice unavailable'"
                            " WHERE id=%s", (row["id"],))
        conn.commit()
        return result or {"skipped": True}
    finally:
        conn.close()


def update_delivery(ident, status, error=None, result_id=None, retry_seconds=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE check_alert_deliveries SET status=%s,error=%s,result_id=%s,
                retry_at=IF(%s IS NULL,NULL,DATE_ADD(UTC_TIMESTAMP(6),INTERVAL %s SECOND)) WHERE id=%s""",
                        (status, error, result_id, retry_seconds, retry_seconds, ident))
            if retry_seconds is not None:
                cur.execute("""UPDATE check_alert_delivery_limits SET not_before=GREATEST(
                    COALESCE(not_before,UTC_TIMESTAMP(6)),DATE_ADD(UTC_TIMESTAMP(6),INTERVAL %s SECOND))
                    WHERE id=1""", (retry_seconds,))
        conn.commit()
    finally:
        conn.close()


def send(bot, row):
    try:
        media = json.loads(row["media"]) if isinstance(row["media"], str) else row["media"]
        title = reading_text(row["body"], media)["title"]
        date = row["published_at"].replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=7)))
        keyboard = types.InlineKeyboardMarkup()
        keyboard.add(types.InlineKeyboardButton(
            "查看详情", web_app=types.WebAppInfo(f"{APP_URL}/check-alerts/{row['alert_id']}")))
        keyboard.add(types.InlineKeyboardButton(
            "管理订阅", web_app=types.WebAppInfo(f"{APP_URL}/subscriptions")))
    except (ValueError, TypeError, KeyError, AttributeError):
        update_delivery(row["id"], "failed", "Invalid notice data; not sent")
        logger.exception("Check notice reminder %s has invalid data", row["id"])
        return
    try:
        result = bot.send_message(
            row["user_id"], f"📍 查车 / 查护照提醒\n{date:%m/%d %H:%M}（柬埔寨时间）\n\n{title}",
            reply_markup=keyboard, disable_web_page_preview=True, timeout=20)
    except apihelper.ApiTelegramException as error:
        code = error.error_code
        if code == 429:
            delay = max(INTERVAL, int(error.result_json.get("parameters", {}).get("retry_after", 30)))
            update_delivery(row["id"], "queued", "Telegram rate limit", retry_seconds=delay)
            logger.warning("Check notice reminder rate limited; waiting %s seconds", delay)
            return
        if code == 403:
            unsubscribe(row["user_id"])
        update_delivery(row["id"], "failed" if code in (400, 403) else "uncertain",
                        f"Telegram error {code}")
        logger.warning("Check notice reminder %s rejected: %s", row["id"], code)
    except Exception:
        update_delivery(row["id"], "uncertain", "Send outcome unknown; inspect before retrying")
        logger.exception("Check notice reminder %s outcome unknown; not automatically resent", row["id"])
    else:
        update_delivery(row["id"], "sent", result_id=result.message_id)


def worker(bot):
    while True:
        try:
            enqueue()
            row = claim()
            if row and not row.get("skipped"):
                send(bot, row)
        except Exception:
            logger.exception("Check notice reminder worker failed; retrying in 5 seconds")
        time.sleep(INTERVAL)


def start_worker(bot):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE check_alert_deliveries SET status='uncertain',"
                        "error='Interrupted during send; inspect manually' WHERE status='sending'")
        conn.commit()
    finally:
        conn.close()
    threading.Thread(target=worker, args=(bot,), daemon=True, name="check-alert-reminders").start()
