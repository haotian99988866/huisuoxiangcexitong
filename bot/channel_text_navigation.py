"""Append text navigation to newly published posts in selected channels."""
import asyncio
import logging
import os
import sqlite3
import threading
import time

import pymysql
from telethon import errors, types

from db import get_conn
from movie_navigation_backfill import _client
from link_registry import label as link_label, url as link_url
from post_navigation import button_rows

logger = logging.getLogger(__name__)
CHANNELS = {
    -1004345293784: "rhgqTg",
    -1003850586724: "omgqTg",
    -1003838356684: "hgsjtg",
    -1004314063033: "gcceTg",
    -1002658880747: "haotianyl299988866",
    -1004348598329: "gcsjht",
    -1004474230570: "jpmtTG",
    -1004275947981: "gcthTg",
    -1004358728930: "dydsjdm",
}
def navigation_rows():
    rows = button_rows()
    return (
        tuple((text, url) for text, url, _, _ in rows[1]),
        ((link_label("nav.home"), link_url("nav.home")),)
        + tuple((text, url) for text, url, _, _ in rows[2]),
        tuple((text, url) for text, url, _, _ in rows[3]),
    )
HEADING = "👇 点击下方文字，立即进入"
TURN_INTERVAL = 3


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def footer(offset=0):
    parts = [HEADING, "\n\n"]
    entities = [types.MessageEntityBold(offset, utf16_length(HEADING))]
    offset += utf16_length(HEADING) + 2
    for row_index, row in enumerate(navigation_rows()):
        if row_index:
            parts.append("\n\n")
            offset += 2
        for index, (text, url) in enumerate(row):
            if index:
                parts.append("     ")
                offset += 5
            entities.append(types.MessageEntityTextUrl(offset, utf16_length(text), url))
            parts.append(text)
            offset += utf16_length(text)
    return "".join(parts), entities


def accepts(message):
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    return message.chat.id in CHANNELS and bool(text and text.strip())


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_text_navigation_jobs (
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                status VARCHAR(16) NOT NULL DEFAULT 'queued',
                result_id BIGINT NULL,
                error VARCHAR(255) NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id,message_id),
                INDEX text_navigation_pending (status,created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("""CREATE TABLE IF NOT EXISTS channel_text_navigation_policy (
                id INT PRIMARY KEY, enabled_at BIGINT NOT NULL,
                not_before DOUBLE NOT NULL DEFAULT 0
            ) ENGINE=InnoDB""")
            cur.execute("INSERT IGNORE INTO channel_text_navigation_policy (id,enabled_at) VALUES (1,%s)",
                        (int(time.time()),))
        conn.commit()
    finally:
        conn.close()
    recover_jobs()


def recover_jobs():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE channel_text_navigation_jobs SET status='queued',"
                        " error='Interrupted while reading; safe to inspect again' WHERE status='reading'")
            cur.execute("UPDATE channel_text_navigation_jobs SET status='uncertain',"
                        " error='Interrupted during edit or send; inspect before retrying' WHERE status='sending'")
        conn.commit()
    finally:
        conn.close()


def enqueue(message):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT enabled_at FROM channel_text_navigation_policy WHERE id=1")
            policy = cur.fetchone()
            if message.date < policy["enabled_at"]:
                return
            cur.execute("INSERT IGNORE INTO channel_text_navigation_jobs (chat_id,message_id)"
                        " VALUES (%s,%s)", (message.chat.id, message.message_id))
        conn.commit()
    finally:
        conn.close()


def claim(prefer_recent=True):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            recent = "(created_at>=CURRENT_TIMESTAMP - INTERVAL 5 MINUTE) DESC," if prefer_recent else ""
            cur.execute("SELECT * FROM channel_text_navigation_jobs WHERE status='queued'"
                        f" ORDER BY {recent}created_at,chat_id,message_id LIMIT 1 FOR UPDATE")
            job = cur.fetchone()
            if job:
                cur.execute("UPDATE channel_text_navigation_jobs SET status='reading' WHERE chat_id=%s AND message_id=%s",
                            (job["chat_id"], job["message_id"]))
        conn.commit()
        return job
    finally:
        conn.close()


def update(job, status, error=None, result_id=None):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE channel_text_navigation_jobs SET status=%s,error=%s,result_id=%s"
                        " WHERE chat_id=%s AND message_id=%s",
                        (status, error, result_id, job["chat_id"], job["message_id"]))
        conn.commit()
    finally:
        conn.close()


def remaining_delay():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT not_before FROM channel_text_navigation_policy WHERE id=1")
            deadline = cur.fetchone()["not_before"]
        return max(0, deadline - time.time())
    finally:
        conn.close()


def postpone(seconds):
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE channel_text_navigation_policy SET not_before=GREATEST(not_before,%s) WHERE id=1",
                        (time.time() + seconds,))
        conn.commit()
    finally:
        conn.close()


async def request(operation):
    while True:
        delay = remaining_delay()
        if delay <= 0:
            break
        await asyncio.sleep(min(delay, 30))
    try:
        return await operation()
    except errors.FloodWaitError as exc:
        postpone(exc.seconds + 60)
        raise


def already_added(message):
    text, entities = footer()
    body = message.message or ""
    if not body.endswith(text):
        return False
    start = utf16_length(body) - utf16_length(text)
    actual = {(item.offset, item.length, item.url) for item in (message.entities or [])
              if isinstance(item, types.MessageEntityTextUrl)}
    heading_present = any(isinstance(item, types.MessageEntityBold)
                          and item.offset == start and item.length == utf16_length(HEADING)
                          for item in (message.entities or []))
    return heading_present and all(
        (start + item.offset, item.length, item.url) in actual
        for item in entities if isinstance(item, types.MessageEntityTextUrl)
    )


def original_preserved(before, after):
    original_entities = [item.to_dict() for item in (before.entities or [])]
    resulting_entities = [item.to_dict() for item in (after.entities or [])]
    if resulting_entities[:len(original_entities)] != original_entities:
        return False
    before_markup = before.reply_markup.to_dict() if before.reply_markup else None
    after_markup = after.reply_markup.to_dict() if after.reply_markup else None
    if before_markup != after_markup:
        return False
    for kind in ("photo", "document"):
        previous = getattr(before, kind, None)
        current = getattr(after, kind, None)
        if previous and (not current or previous.id != current.id):
            return False
    return True


async def process(client, channel, job):
    message = await request(lambda: client.get_messages(channel, ids=job["message_id"]))
    if not message or not (message.message or "").strip():
        update(job, "skipped", "Message missing or no longer has text")
        return
    if already_added(message):
        update(job, "sent", result_id=message.id)
        return
    original = message.message
    if original.endswith(footer()[0]):
        update(job, "failed", "Existing navigation text has different links; inspect manually")
        logger.error("Existing text navigation differs: %s:%s", job["chat_id"], job["message_id"])
        return
    suffix, entities = footer(utf16_length(original) + 2)
    combined = original + "\n\n" + suffix
    is_text = message.media is None or isinstance(message.media, types.MessageMediaWebPage)
    limit = 4096 if is_text else 1024
    update(job, "sending")
    try:
        if utf16_length(combined) <= limit:
            result = await request(lambda: client.edit_message(
                channel, message.id, text=combined,
                formatting_entities=[*(message.entities or []), *entities],
                buttons=message.reply_markup,
                link_preview=isinstance(message.media, types.MessageMediaWebPage)))
            if (not isinstance(result, types.Message) or result.id != message.id or result.message != combined
                    or not already_added(result) or not original_preserved(message, result)):
                update(job, "uncertain", "Edit response requires manual verification")
                logger.error("Text navigation edit requires verification: %s:%s", job["chat_id"], job["message_id"])
                return
        else:
            standalone, standalone_entities = footer()
            result = await request(lambda: client.send_message(
                channel, standalone, formatting_entities=standalone_entities,
                link_preview=False, silent=True))
            if not isinstance(result, types.Message) or result.message != standalone or not already_added(result):
                update(job, "uncertain", "Companion response requires manual verification")
                logger.error("Text navigation companion requires verification: %s:%s", job["chat_id"], job["message_id"])
                return
    except errors.FloodWaitError:
        update(job, "queued", "Telegram rate limited; waiting")
        raise
    except errors.RPCError as exc:
        status = "failed" if exc.code in (400, 403) else "uncertain"
        update(job, status, f"Telegram error {exc.code}")
        logger.exception("Text navigation rejected: %s:%s", job["chat_id"], job["message_id"])
        return
    except (OSError, asyncio.TimeoutError):
        update(job, "uncertain", "Edit or send outcome unknown; inspect before retrying")
        logger.exception("Text navigation outcome unknown: %s:%s", job["chat_id"], job["message_id"])
        return
    update(job, "sent", result_id=result.id)
    logger.info("Text navigation completed: %s:%s", job["chat_id"], job["message_id"])


async def worker():
    client = _client()
    channels = {}
    recover_needed = False
    turn = 0
    try:
        recover_jobs()
        await client.connect()
        if not await request(client.is_user_authorized):
            raise RuntimeError("Telegram publisher session is not authorized")
        me = await request(client.get_me)
        if not me or not me.bot or str(me.id) != os.environ.get("TELEGRAM_BOT_TOKEN", "").partition(":")[0]:
            raise RuntimeError("Telegram publisher identity does not match the configured bot")
        logger.warning("Channel text navigation READY: %s channels", len(CHANNELS))
        while True:
            job = None
            try:
                if recover_needed:
                    recover_jobs()
                    recover_needed = False
                if not client.is_connected():
                    await client.connect()
                    channels.clear()
                job = claim(prefer_recent=turn < 3)
                if not job:
                    await asyncio.sleep(2)
                    continue
                chat_id = job["chat_id"]
                if chat_id not in CHANNELS:
                    update(job, "failed", "Channel is no longer authorized")
                    continue
                if chat_id not in channels:
                    channel = await request(lambda: client.get_entity(CHANNELS[chat_id]))
                    if (not isinstance(channel, types.Channel) or not channel.broadcast
                            or -1000000000000 - channel.id != chat_id):
                        update(job, "failed", "Channel identity changed")
                        continue
                    channels[chat_id] = channel
                await process(client, channels[chat_id], job)
            except errors.FloodWaitError as exc:
                if job:
                    update(job, "queued", "Telegram rate limited; waiting")
                logger.warning("Text navigation rate limited for %s seconds", exc.seconds)
            except errors.RPCError as exc:
                if job:
                    status = "failed" if exc.code in (400, 401, 403) else "queued"
                    update(job, status, f"Telegram read error {exc.code}")
                logger.exception("Text navigation read failed")
                await asyncio.sleep(30)
            except (OSError, asyncio.TimeoutError):
                if job:
                    update(job, "queued", "Read failed; will retry")
                logger.exception("Text navigation read failed")
                await asyncio.sleep(30)
            except pymysql.MySQLError:
                recover_needed = True
                logger.exception("Text navigation database unavailable")
                await asyncio.sleep(30)
            finally:
                if job:
                    turn = (turn + 1) % 4
                    if not recover_needed:
                        postpone(TURN_INTERVAL)
                    await asyncio.sleep(TURN_INTERVAL)
    finally:
        await client.disconnect()


def run_worker():
    while True:
        try:
            asyncio.run(worker())
        except (OSError, asyncio.TimeoutError, errors.ServerError, errors.FloodWaitError, pymysql.MySQLError):
            logger.exception("Text navigation connection stopped; retrying")
            time.sleep(30)
        except (RuntimeError, ValueError, sqlite3.Error):
            logger.exception("Text navigation worker stopped; manual inspection required")
            return


def start_worker():
    ensure_tables()
    threading.Thread(target=run_worker, daemon=True, name="channel-text-navigation").start()
    logger.info("Channel text navigation worker starting")
