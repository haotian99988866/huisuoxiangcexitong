"""Rate-limited, resumable updates to indexed movie-channel video buttons."""
import asyncio
from contextlib import closing
from logging.handlers import RotatingFileHandler
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

from dotenv import load_dotenv
import pymysql
from telethon import TelegramClient, errors, types
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession

from channel_sync import credentials, resolve_channel, state_directory
from db import get_conn
from movie_navigation import movie_button_rows, movie_buttons
from movie_ingest import SOURCES, store_path
from movies import MOVIE_CHANNEL_ID, MOVIE_CHANNEL_USERNAME
from post_navigation import check_alert_row
from welcome import BOT_URL, CONTACT_URL

logger = logging.getLogger(__name__)
LOCK_NAME = "movie_navigation_backfill"
INTERVAL_SECONDS = 60
BATCH_SIZE = 20
SCAN_SECONDS = 6 * 60 * 60


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS movie_navigation_policy (
                id INT PRIMARY KEY, next_request_at DATETIME NULL, next_scan_at DATETIME NULL
            ) ENGINE=InnoDB""")
            cur.execute("""CREATE TABLE IF NOT EXISTS movie_navigation_jobs (
                message_id BIGINT PRIMARY KEY, status VARCHAR(16) NOT NULL,
                error VARCHAR(255) NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    ON UPDATE CURRENT_TIMESTAMP,
                INDEX idx_movie_navigation_status (status, message_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            cur.execute("INSERT IGNORE INTO movie_navigation_policy(id) VALUES(1)")
        conn.commit()
    finally:
        conn.close()


def _layout(markup):
    if not markup:
        return ()
    result = []
    for row in markup.rows:
        items = []
        for button in row.buttons:
            url = getattr(getattr(button, "type", None), "url", None)
            if not url:
                return None
            items.append((button.text, url))
        result.append(tuple(items))
    return tuple(result)


LEGACY_MOVIE_MARKUP = (
    (("外送", "https://t.me/qihaogg01/24437"),
     ("福利专区", "https://t.me/cryymk"),
     ("会所", "https://t.me/wnshs01/22455")),
    (("🎬 影视目录", "https://t.me/haotianzhaopian_bot?startapp=movies"),),
    (("昊天机器人助理", "https://t.me/haotianzhaopian_bot"),
     ("联系昊天", "https://t.me/haotian99988866")),
)
LEGACY_SCREENSHOT_MARKUP = (
    (("外送", "https://t.me/qihaogg01/24437"),
     ("福利专区", "https://t.me/cryymk"),
     ("会所", "https://t.me/wnshs01/22455")),
    (("东南亚大事件（无广告版）", "https://t.me/haotiancm99988866"),),
    (("昊天机器人助理", "https://t.me/haotianzhaopian_bot"),
     ("联系昊天", "https://t.me/haotian99988866")),
)


def _desired_markup():
    return tuple(tuple((text, url) for text, url, _ in row) for row in movie_button_rows())


def _check_pair():
    label, url, _, _ = check_alert_row()[0]
    return ((label, url),)


def _recognized(markup):
    layout = _layout(markup)
    old = ((("🤖 进入机器人", BOT_URL), ("💬 联系昊天", CONTACT_URL)),)
    desired = _desired_markup()
    check = _check_pair()
    return layout in ((), old, LEGACY_SCREENSHOT_MARKUP, LEGACY_MOVIE_MARKUP,
                      LEGACY_MOVIE_MARKUP + (check,), desired, desired + (check,))


def _styles_match(markup):
    layout = _layout(markup)
    desired = _desired_markup()
    check = _check_pair()
    if layout not in (desired, desired + (check,)):
        return False
    for row, expected_row in zip(markup.rows, movie_button_rows()):
        for button, (_, _, color) in zip(row.buttons, expected_row):
            style = getattr(button, "style", None)
            if not style or not getattr(style, f"bg_{color}", False):
                return False
    if len(markup.rows) > len(movie_button_rows()):
        style = getattr(markup.rows[-1].buttons[0], "style", None)
        if not style or not getattr(style, "bg_primary", False):
            return False
    return True


def _unchanged_media(before, after):
    def entities(message):
        return [entity.to_dict() for entity in getattr(message, "entities", None) or []]

    return (after and after.id == before.id and after.video and before.document and after.document
            and before.document.id == after.document.id and before.message == after.message
            and entities(before) == entities(after) and _styles_match(after.reply_markup))


def _update(cur, conn, message_id, status, error=None):
    cur.execute("UPDATE movie_navigation_jobs SET status=%s,error=%s WHERE message_id=%s",
                (status, error, message_id))
    conn.commit()


def _cooldown(cur, conn, seconds):
    cur.execute("UPDATE movie_navigation_policy SET next_request_at="
                "DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND) WHERE id=1",
                (max(INTERVAL_SECONDS, seconds),))
    conn.commit()


def _client():
    path = state_directory() / "publisher.session"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        saved = db.execute("SELECT dc_id,server_address,port,auth_key FROM sessions").fetchone()
        cached = db.execute("SELECT id,hash,username,name FROM entities").fetchall()
    if not saved:
        raise RuntimeError("电影发布机器人会话不存在")
    session = MemorySession()
    session.set_dc(*saved[:3])
    session.auth_key = AuthKey(saved[3])
    session.process_entities([
        types.Channel(id=-ident - 1000000000000, access_hash=access_hash,
                      title=name or "", username=username, broadcast=True,
                      photo=types.ChatPhotoEmpty(), date=None)
        for ident, access_hash, username, name in cached if ident < -1000000000000
    ])
    return TelegramClient(session, *credentials(), receive_updates=False, flood_sleep_threshold=0)


def _media_cooldown():
    deadline = 0.0
    for source in SOURCES:
        path = store_path(state_directory(), source)
        if not path.exists():
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM settings WHERE key='not_before'").fetchone()
        if row:
            deadline = max(deadline, float(row[0]))
    return max(0, int(deadline - time.time()) + 1)


async def _process(client, cur, conn, jobs):
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("电影发布机器人会话未授权")
    me = await client.get_me()
    if not me.bot or str(me.id) != os.environ.get("TELEGRAM_BOT_TOKEN", "").partition(":")[0]:
        raise RuntimeError("电影发布机器人身份不匹配")
    channel = await resolve_channel(client, int(MOVIE_CHANNEL_ID.removeprefix("-100")),
                                    MOVIE_CHANNEL_USERNAME)
    permissions = await client.get_permissions(channel, me)
    if not permissions.is_admin or not permissions.edit_messages:
        raise RuntimeError("机器人缺少电影频道编辑权限")
    messages = await client.get_messages(channel, ids=[job["message_id"] for job in jobs])
    by_id = {message.id: message for message in messages if message}
    for job in jobs:
        message_id = job["message_id"]
        message = by_id.get(message_id)
        if not message or not message.video:
            _update(cur, conn, message_id, "skipped", "Message missing or no longer a video")
        elif message.fwd_from or message.grouped_id:
            _update(cur, conn, message_id, "skipped", "Forward or media group requires manual review")
        elif not _recognized(message.reply_markup):
            _update(cur, conn, message_id, "skipped", "Existing custom buttons require manual review")
        elif _styles_match(message.reply_markup):
            _update(cur, conn, message_id, "done")
        elif _layout(message.reply_markup) == _desired_markup() + (_check_pair(),):
            _update(cur, conn, message_id, "skipped", "New navigation style requires manual review")
        elif _layout(message.reply_markup) not in (
                (), ((("🤖 进入机器人", BOT_URL), ("💬 联系昊天", CONTACT_URL)),)):
            _update(cur, conn, message_id, "done")
        else:
            cur.execute("UPDATE movie_navigation_jobs SET status='applying',error=NULL WHERE message_id=%s",
                        (message_id,))
            _cooldown(cur, conn, INTERVAL_SECONDS)
            try:
                updated = await client.edit_message(channel, message_id, buttons=movie_buttons())
            except errors.FloodWaitError as exc:
                _cooldown(cur, conn, exc.seconds + 1)
                _update(cur, conn, message_id, "pending", f"Telegram flood wait: {exc.seconds}")
                logger.warning("Movie button flood wait: %s seconds", exc.seconds)
                return
            except errors.RPCError as exc:
                _update(cur, conn, message_id, "failed", f"Telegram {type(exc).__name__}")
                logger.error("Movie button update %s failed: %s", message_id, type(exc).__name__)
                return
            except (OSError, asyncio.TimeoutError) as exc:
                _update(cur, conn, message_id, "uncertain", type(exc).__name__)
                logger.error("Movie button update %s outcome uncertain: %s", message_id, type(exc).__name__)
                return
            if not _unchanged_media(message, updated):
                _update(cur, conn, message_id, "uncertain", "Response did not match original video and buttons")
                logger.error("Movie button update %s response mismatch", message_id)
                return
            _update(cur, conn, message_id, "done")
            logger.info("Movie buttons updated: %s", message_id)
            return


async def run_once():
    conn = get_conn()
    locked = False
    client = None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s,0) AS acquired", (LOCK_NAME,))
            locked = bool(cur.fetchone()["acquired"])
            if not locked:
                return
            cur.execute("UPDATE movie_navigation_jobs SET status='uncertain',"
                        "error='Interrupted during edit; inspect before retry' WHERE status='applying'")
            cur.execute("SELECT next_request_at IS NULL OR next_request_at<=UTC_TIMESTAMP() AS ready,"
                        "next_scan_at IS NULL OR next_scan_at<=UTC_TIMESTAMP() AS scan_due "
                        "FROM movie_navigation_policy WHERE id=1")
            policy = cur.fetchone()
            if policy["scan_due"]:
                cur.execute("INSERT IGNORE INTO movie_navigation_jobs(message_id,status) "
                            "SELECT message_id,'pending' FROM movie_videos WHERE channel_id=%s",
                            (MOVIE_CHANNEL_ID,))
                cur.execute("UPDATE movie_navigation_policy SET next_scan_at="
                            "DATE_ADD(UTC_TIMESTAMP(),INTERVAL %s SECOND) WHERE id=1", (SCAN_SECONDS,))
            conn.commit()
            if not policy["ready"]:
                return
            wait = _media_cooldown()
            if wait:
                _cooldown(cur, conn, wait)
                logger.info("Movie ingestion cooldown active; waiting %s seconds", wait)
                return
            cur.execute("SELECT message_id FROM movie_navigation_jobs WHERE status='pending' "
                        "ORDER BY message_id DESC LIMIT %s", (BATCH_SIZE,))
            jobs = cur.fetchall()
            if not jobs:
                return
            client = _client()
            try:
                await _process(client, cur, conn, jobs)
            except errors.FloodWaitError as exc:
                _cooldown(cur, conn, exc.seconds + 1)
                logger.warning("Movie button read flood wait: %s seconds", exc.seconds)
    finally:
        if client:
            await client.disconnect()
        if locked:
            with conn.cursor() as cur:
                cur.execute("SELECT RELEASE_LOCK(%s)", (LOCK_NAME,))
        conn.close()


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    log_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Huisuo" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers = [RotatingFileHandler(log_dir / "movie-navigation-backfill.log",
                                    maxBytes=2 * 1024 * 1024, backupCount=4, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    try:
        ensure_tables()
        asyncio.run(run_once())
    except (RuntimeError, ValueError) as exc:
        logger.error("Movie navigation backfill failed: %s", exc)
        raise
    except (pymysql.MySQLError, sqlite3.Error, errors.RPCError, OSError) as exc:
        logger.error("Movie navigation backfill failed: %s", type(exc).__name__)
        raise


if __name__ == "__main__":
    main()
