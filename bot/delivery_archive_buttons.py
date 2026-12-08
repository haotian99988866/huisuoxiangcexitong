"""Opt-in archive caption links; legacy button queue names are retained."""
import asyncio
import json
import logging
import os
import threading
from functools import lru_cache

import pymysql
from telethon import errors, types, utils

from channel_text_navigation import original_preserved, utf16_length
from config.channels import LISTEN_CHANNELS
from db import get_conn
from delivery_posts import permitted_rows
from movie_navigation_backfill import _client


logger = logging.getLogger(__name__)
CHANNELS = {config["venue_id"]: channel for channel, config in LISTEN_CHANNELS.items()
            if config["venue_id"] in {7, 8, 9}}
CHANNEL_NAMES = {7: "haotianws99988866", 8: "haotiantk99988866", 9: "jinb201"}


@lru_cache(maxsize=256)
def _report_review(channel_id, message_id, reason):
    logger.warning("Archive buttons need review channel=%s message=%s: %s",
                   channel_id, message_id, reason)


def build_plan(rows):
    """Do not infer identity or turn ordinary attendance into archive media."""
    public_rows = [
        row for row in rows
        if row.get("person_id") is None or (
            row.get("profile_id") == row["person_id"]
            and row.get("deleted_at") is None and row.get("merged_into_id") is None
            and row.get("consent_status") == "granted"
        )
    ]
    visible = {
        row["id"] for venue_id in CHANNELS
        for row in permitted_rows([row for row in public_rows if row["venue_id"] == venue_id])
    }
    groups = {}
    for row in rows:
        if row["media_type"] not in {"photo", "video"}:
            continue
        key = (row["venue_id"], str(row["channel_id"]),
               f"g:{row['media_group_id']}" if row.get("media_group_id") else f"m:{row['message_id']}")
        groups.setdefault(key, []).append(row)
    edits, review = [], []
    for (venue_id, channel_id, key), media in groups.items():
        if CHANNELS.get(venue_id) != channel_id or not any(row["archive_only"] for row in media):
            continue
        target = {"venue_id": venue_id, "channel_id": channel_id,
                  "message_id": min(row["message_id"] for row in media)}
        owners = {row.get("person_id") for row in media}
        if (len(owners) != 1 or None in owners
                or not all(row["archive_only"] and row.get("ingest_status") == "ready"
                           for row in media)):
            review.append({**target, "reason": "档案归属未统一或媒体尚未完成归档", "group": key})
        elif not all(row["id"] in visible for row in media):
            review.append({**target, "reason": "本组存在非公开媒体", "group": key})
        else:
            edits.append({**target, "person_id": next(iter(owners))})
    return sorted(edits, key=lambda item: (item["venue_id"], item["message_id"])), review


def read_plan(cur):
    cur.execute("""
        SELECT m.*,p.id AS profile_id,p.deleted_at,p.merged_into_id,p.consent_status
        FROM delivery_media m LEFT JOIN delivery_people p ON p.id=m.person_id
        WHERE m.venue_id IN (7,8,9) ORDER BY m.message_id,m.id
    """)
    return build_plan(cur.fetchall())


def archive_footer(venue_id, person_id):
    if type(venue_id) is not int or venue_id not in CHANNELS or type(person_id) is not int or person_id <= 0:
        raise ValueError("Invalid archive button identity")
    return (f"人员档案 · {person_id}｜查看档案",
            f"https://t.me/haotianzhaopian_bot?startapp=archive_{venue_id}_{person_id}")


async def append_archive_link(client, item):
    channel = await client.get_input_entity(CHANNEL_NAMES[item["venue_id"]])
    if utils.get_peer_id(channel) != int(item["channel_id"]):
        raise ValueError("Archive link channel identity mismatch")
    message = await client.get_messages(channel, ids=item["message_id"])
    if not message or not (message.photo or message.document):
        return "review", "SourceMediaMissing"
    label, url = archive_footer(item["venue_id"], item["person_id"])
    original = message.message or ""
    offset = utf16_length(original) - utf16_length(label)
    if original.endswith(label):
        if any(isinstance(entity, types.MessageEntityTextUrl)
               and entity.offset == offset and entity.length == utf16_length(label)
               and entity.url == url for entity in message.entities or []):
            return "done", None
        return "review", "ExistingArchiveLinkDiffers"
    if "｜查看档案" in original:
        return "review", "ExistingArchiveLabelDiffers"
    separator = "\n\n" if original else ""
    combined = original + separator + label
    if utf16_length(combined) > 1024:
        return "review", "CaptionTooLong"
    entity = types.MessageEntityTextUrl(
        utf16_length(original + separator), utf16_length(label), url)
    result = await client.edit_message(
        channel, message.id, text=combined,
        formatting_entities=[*(message.entities or []), entity],
        buttons=message.reply_markup, link_preview=False,
    )
    if (not isinstance(result, types.Message) or result.id != message.id
            or result.message != combined or not original_preserved(message, result)
            or not any(isinstance(value, types.MessageEntityTextUrl)
                       and value.to_dict() == entity.to_dict()
                       for value in result.entities or [])):
        return "review", "CaptionNotConfirmed"
    return "done", None


def ensure_tables():
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS delivery_archive_buttons (
                    channel_id VARCHAR(40) NOT NULL,message_id BIGINT NOT NULL,
                    person_id BIGINT NOT NULL,status VARCHAR(16) NOT NULL,
                    error VARCHAR(64) NULL,PRIMARY KEY(channel_id,message_id)
                ) ENGINE=InnoDB
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS delivery_archive_button_policy (
                    id INT PRIMARY KEY,next_request_at DATETIME(6) NULL
                ) ENGINE=InnoDB
            """)
            cur.execute("INSERT IGNORE INTO delivery_archive_button_policy(id) VALUES(1)")
        conn.commit()
    finally:
        conn.close()


async def process_once(client):
    conn = get_conn()
    locked = False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK('delivery_archive_buttons',0) AS acquired")
            locked = bool(cur.fetchone()["acquired"])
            if not locked:
                return False
            cur.execute("""
                SELECT next_request_at IS NOT NULL AND next_request_at>NOW(6) AS waiting
                FROM delivery_archive_button_policy WHERE id=1
            """)
            if cur.fetchone()["waiting"]:
                return False
            plan, review = read_plan(cur)
            for item in review:
                _report_review(item["channel_id"], item["message_id"], item["reason"])
            cur.execute("SELECT * FROM delivery_archive_buttons")
            previous = {(row["channel_id"], row["message_id"]): row for row in cur.fetchall()}
            for item in plan:
                key = (item["channel_id"], item["message_id"])
                state = previous.get(key)
                if (state and state["person_id"] == item["person_id"]
                        and state["status"] in {"done", "failed", "review"}):
                    continue
                cur.execute("""
                    INSERT INTO delivery_archive_buttons(channel_id,message_id,person_id,status)
                    VALUES(%s,%s,%s,'pending')
                    ON DUPLICATE KEY UPDATE person_id=VALUES(person_id),status='pending',error=NULL
                """, (*key, item["person_id"]))
                cur.execute("""
                    UPDATE delivery_archive_button_policy
                    SET next_request_at=DATE_ADD(NOW(6),INTERVAL 5 SECOND) WHERE id=1
                """)
                conn.commit()
                status, error, delay = "done", None, 5
                try:
                    status, error = await append_archive_link(client, item)
                    if error:
                        logger.warning("Archive caption needs review channel=%s message=%s: %s", *key, error)
                except errors.FloodWaitError as exc:
                    logger.warning("Archive caption rate limited; waiting %ss", exc.seconds + 60)
                    status, error, delay = "pending", "Telegram429", max(5, exc.seconds + 60)
                except errors.RPCError as exc:
                    logger.exception("Archive caption edit rejected channel=%s message=%s", *key)
                    status = "failed" if exc.code in (400, 403) else "pending"
                    error, delay = f"Telegram{exc.code}", 60
                except (OSError, asyncio.TimeoutError) as exc:
                    logger.exception("Archive caption edit interrupted channel=%s message=%s", *key)
                    status, error, delay = "pending", type(exc).__name__, 60
                cur.execute("""
                    UPDATE delivery_archive_buttons SET status=%s,error=%s
                    WHERE channel_id=%s AND message_id=%s
                """, (status, error, *key))
                cur.execute("""
                    UPDATE delivery_archive_button_policy
                    SET next_request_at=DATE_ADD(NOW(6),INTERVAL %s SECOND) WHERE id=1
                """, (delay,))
                conn.commit()
                return True
            return False
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            if locked:
                with conn.cursor() as cur:
                    cur.execute("SELECT RELEASE_LOCK('delivery_archive_buttons')")
        finally:
            conn.close()


def start_worker(bot):
    if os.getenv("DELIVERY_ARCHIVE_BUTTONS_ENABLED") != "1":
        return
    ensure_tables()

    async def run():
        while True:
            client = None
            try:
                client = _client()
                await client.connect()
                me = await client.get_me()
                if not me or not me.bot or str(me.id) != bot.token.partition(":")[0]:
                    raise ValueError("Archive caption publisher identity mismatch")
                while True:
                    await process_once(client)
                    await asyncio.sleep(5)
            except errors.FloodWaitError as exc:
                logger.warning("Archive caption connection rate limited for %ss", exc.seconds + 60)
                await asyncio.sleep(exc.seconds + 60)
            except (pymysql.MySQLError, ValueError, RuntimeError, OSError, errors.RPCError):
                logger.exception("Delivery archive caption worker failed")
                await asyncio.sleep(60)
            finally:
                if client:
                    await client.disconnect()

    threading.Thread(target=lambda: asyncio.run(run()), daemon=True,
                     name="delivery-archive-links").start()
    logger.warning("Delivery archive caption links READY: original posts; at least 5s between edits")


if __name__ == "__main__":
    connection = get_conn()
    try:
        with connection.cursor() as cursor:
            edits, review = read_plan(cursor)
        print(json.dumps({"edits": edits, "review": review}, ensure_ascii=False, indent=2))
    finally:
        connection.close()
