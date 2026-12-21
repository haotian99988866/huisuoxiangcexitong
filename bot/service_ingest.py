"""Collect approved housing and rental channels, then publish new listings."""
import argparse
import asyncio
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from dotenv import load_dotenv

import pymysql
from telethon import Button, TelegramClient, errors, types
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession

from channel_sync import (
    JobStore, complete_album, credentials, download_post_media, single_instance,
    split_telegram_text, state_directory,
)
from operations_health import record_worker_failure, record_worker_heartbeat
from post_navigation import channel_button_rows
import service_posts


logger = logging.getLogger(__name__)
INTERVAL = 5
SCAN_LIMIT = 50
CAPTION_CHECK_INTERVAL = 6 * 60 * 60
CAPTION_REQUEST_SPACING = 60


class ServiceStore(JobStore):
    def __init__(self, path):
        super().__init__(path)
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS service_progress (
                source INTEGER PRIMARY KEY, boundary INTEGER NOT NULL,
                history INTEGER NOT NULL DEFAULT 0, live INTEGER NOT NULL,
                complete INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS service_settings (key TEXT PRIMARY KEY,value REAL NOT NULL);
        """)
        self.ensure_channel_publish()

    def ensure_caption_checks(self):
        self.connection.execute("""CREATE TABLE IF NOT EXISTS service_caption_checks (
            source INTEGER NOT NULL, job_key TEXT NOT NULL, next_check REAL NOT NULL,
            PRIMARY KEY (source,job_key)
        )""")
        self.connection.commit()

    def initialize(self, source, latest):
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO service_progress(source,boundary,live) VALUES(?,?,?)",
                (source, latest, latest))

    def cursor(self, source):
        return self.connection.execute("SELECT * FROM service_progress WHERE source=?", (source,)).fetchone()

    def deadline(self):
        row = self.connection.execute(
            "SELECT value FROM service_settings WHERE key='not_before'").fetchone()
        return row[0] if row else 0

    def channel_publish_paused(self):
        row = self.connection.execute(
            "SELECT value FROM service_settings WHERE key='channel_publish_paused'").fetchone()
        return bool(row and float(row[0]))

    def postpone(self, seconds):
        with self.connection:
            self.connection.execute(
                "INSERT INTO service_settings VALUES('not_before',?)"
                " ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)",
                (time.time() + seconds,))

    async def request(self, operation):
        while self.deadline() > time.time():
            await asyncio.sleep(min(30, self.deadline() - time.time()))
        try:
            return await operation()
        except errors.FloodWaitError as error:
            self.postpone(error.seconds + 1)
            raise
        finally:
            self.postpone(INTERVAL)

    def pending(self, source, service):
        return self.connection.execute(
            "SELECT * FROM jobs WHERE source=? AND target=? AND status='queued'"
            " ORDER BY is_backfill,rowid LIMIT 1", (source, service)).fetchone()

    def caption_due(self, source, key):
        row = self.connection.execute(
            "SELECT next_check FROM service_caption_checks WHERE source=? AND job_key=?",
            (source, key)).fetchone()
        return row is None or row[0] <= time.time()

    def mark_caption_check(self, source, key):
        with self.connection:
            self.connection.execute(
                "INSERT INTO service_caption_checks VALUES(?,?,?)"
                " ON CONFLICT(source,job_key) DO UPDATE SET next_check=excluded.next_check",
                (source, key, time.time() + CAPTION_CHECK_INTERVAL))

    def ensure_channel_publish(self):
        self.connection.execute("""CREATE TABLE IF NOT EXISTS service_channel_posts (
            category TEXT NOT NULL, post_id INTEGER NOT NULL, job_key TEXT NOT NULL,
            published_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
            result_ids TEXT, error TEXT,
            PRIMARY KEY (category, post_id)
        )""")
        self.connection.commit()

    def recover_channel_publish(self):
        with self.connection:
            self.connection.execute(
                "UPDATE service_channel_posts SET status='uncertain',"
                "error='Interrupted during channel publish; inspect target manually'"
                " WHERE status='sending'")

    def queue_channel_backfill(self, category, rows):
        with self.connection:
            for row in rows:
                published = row["published_at"]
                stamp = published.isoformat() if hasattr(published, "isoformat") else str(published)
                self.connection.execute(
                    "INSERT OR IGNORE INTO service_channel_posts"
                    "(category,post_id,job_key,published_at,status) VALUES(?,?,?,?, 'queued')",
                    (category, row["id"], row["job_key"], stamp))

    def pending_channel_backfill(self, category):
        return self.connection.execute(
            "SELECT * FROM service_channel_posts WHERE category=? AND status='queued'"
            " ORDER BY published_at, post_id LIMIT 1", (category,)).fetchone()

    def update_channel_post(self, category, post_id, status, *, result_ids=None, error=None):
        with self.connection:
            self.connection.execute(
                "UPDATE service_channel_posts SET status=?, result_ids=?, error=?"
                " WHERE category=? AND post_id=?",
                (status, json.dumps(result_ids) if result_ids is not None else None,
                 error, category, post_id))

    def mark_channel_published(self, category, post_id, job_key, published_at, result_ids):
        stamp = published_at.isoformat() if hasattr(published_at, "isoformat") else str(published_at)
        with self.connection:
            self.connection.execute(
                "INSERT INTO service_channel_posts"
                "(category,post_id,job_key,published_at,status,result_ids,error)"
                " VALUES(?,?,?,?, 'done', ?, NULL)"
                " ON CONFLICT(category, post_id) DO UPDATE SET"
                " status='done', result_ids=excluded.result_ids, error=NULL",
                (category, post_id, job_key, stamp, json.dumps(result_ids)))


async def scan(reader, channel, service, store, *, historical):
    state = store.cursor(channel.id)
    if historical and state["complete"]:
        return
    options = {"limit": SCAN_LIMIT, "reverse": True,
               "min_id": state["history"] if historical else state["live"]}
    if historical:
        options["max_id"] = state["boundary"] + 1
        if not state["history"]:
            options["offset_date"] = service_posts.START_AT - timedelta(seconds=1)

    async def fetch():
        return [message async for message in reader.iter_messages(channel, **options)]

    messages = await store.request(fetch)
    groups = []
    for message in messages:
        if message.grouped_id and groups and groups[-1][0].grouped_id == message.grouped_id:
            groups[-1].append(message)
        else:
            groups.append([message])
    column = "history" if historical else "live"
    for index, group in enumerate(groups):
        if len(messages) == SCAN_LIMIT and index == len(groups) - 1:
            break
        if time.time() - group[-1].date.timestamp() < 10:
            return
        complete = await store.request(lambda: complete_album(reader, channel, group)) if group[0].grouped_id else group
        if time.time() - complete[-1].date.timestamp() < 10:
            return
        if all(message.date >= service_posts.START_AT for message in complete):
            store.enqueue(channel.id, service, [message.id for message in complete],
                          min(message.date for message in complete).timestamp(), is_backfill=historical)
        with store.connection:
            store.connection.execute(
                f"UPDATE service_progress SET {column}=MAX({column},?) WHERE source=?",
                (complete[-1].id, channel.id))
    if historical and len(messages) < SCAN_LIMIT:
        with store.connection:
            store.connection.execute("UPDATE service_progress SET complete=1 WHERE source=?", (channel.id,))


def listing_buttons():
    return [[Button.url(text, url, style=style) for text, url, _, style in row]
            for row in channel_button_rows()]


def listing_button_message_id(messages):
    chosen = None
    for message in messages:
        if message is None:
            continue
        if (getattr(message, "message", None) or "").strip():
            chosen = message.id
    if chosen is None:
        present = [message.id for message in messages if message is not None]
        if not present:
            raise ValueError("Published listing messages are unavailable")
        chosen = present[-1]
    return chosen


async def publish_listing(bot, target, store, body, media, progress=None):
    paths = [str(service_posts.local_media_path(item["filename"])) for item in media]
    missing = [path for path in paths if not Path(path).exists()]
    if missing:
        raise ValueError("Service channel publish media is missing")
    separate_text = (not paths) or len(paths) > 1 or len((body or "").encode("utf-16-le")) // 2 > 1024
    buttons = listing_buttons()
    result_ids = []
    if paths:
        captions = [""] * len(paths) if separate_text else [body]
        media_buttons = None if separate_text else buttons
        sent = await store.request(lambda: bot.send_file(
            target, paths if len(paths) > 1 else paths[0],
            caption=captions if len(paths) > 1 else captions[0], parse_mode=None,
            buttons=media_buttons))
        sent = sent if isinstance(sent, list) else [sent]
        result_ids.extend(message.id for message in sent)
        if progress:
            progress(result_ids)
    if body and (separate_text or not paths):
        parts = split_telegram_text(body)
        for index, part in enumerate(parts):
            text_buttons = buttons if index == len(parts) - 1 else None
            sent = await store.request(lambda part=part, text_buttons=text_buttons: bot.send_message(
                target, part, parse_mode=None, link_preview=False,
                reply_to=result_ids[0] if result_ids else None, buttons=text_buttons))
            result_ids.append(sent.id)
            if progress:
                progress(result_ids)
    if not result_ids:
        raise ValueError("Service channel publish produced no Telegram message")
    return result_ids


async def attach_listing_buttons(bot, target, store, result_ids):
    messages = await store.request(lambda: bot.get_messages(target, ids=result_ids))
    if not isinstance(messages, list):
        messages = [messages]
    message_id = listing_button_message_id(messages)
    try:
        await store.request(lambda: bot.edit_message(
            target, message_id, buttons=listing_buttons()))
    except errors.MessageNotModifiedError:
        pass
    return message_id


async def collect(reader, channel, service, store, job, bot=None, target=None):
    current = await store.request(lambda: reader.get_entity(channel))
    if current.id != channel.id or getattr(current, "noforwards", False):
        raise ValueError("Service source identity or content permission changed")
    ids = json.loads(job["message_ids"])
    messages = await store.request(lambda: reader.get_messages(channel, ids=ids))
    if not messages or len(messages) != len(ids) or any(message is None for message in messages):
        raise ValueError("Service source message is unavailable; not indexing a partial album")
    if getattr(channel, "noforwards", False) or any(getattr(message, "noforwards", False) for message in messages):
        raise ValueError("Protected service content cannot be collected")
    if any(message.date < service_posts.START_AT for message in messages):
        raise ValueError("Service source message precedes authorized start")
    complete = await store.request(lambda: complete_album(reader, channel, messages)) if messages[0].grouped_id else messages
    if [message.id for message in complete] != ids:
        raise ValueError("Service album membership changed; manual inspection required")
    media = await download_post_media(reader, messages, channel.id, service_posts.local_media_path,
                                     request=store.request)
    body = "\n\n".join(service_posts.clean_body(message.message, getattr(message, "entities", ()))
                      for message in messages if message.message).strip()
    if not media and not body:
        store.update(job, "skipped", error="No supported pictures, videos or text")
        logger.warning("Skipped unsupported service message category=%s ids=%s", service, ids)
        return
    await asyncio.to_thread(service_posts.save, service, f"{channel.id}:{job['job_key']}",
                            ids, body, media, min(message.date for message in messages))
    result_ids = None
    if (bot is not None and target is not None and not job["is_backfill"]
            and not store.channel_publish_paused()):
        store.update(job, "sending")
        try:
            result_ids = await publish_listing(
                bot, target, store, body, media,
                progress=lambda ids: store.update(job, "sending", result_ids=ids))
        except errors.FloodWaitError:
            current = store.connection.execute(
                "SELECT result_ids FROM jobs WHERE source=? AND target=? AND job_key=?",
                (job["source"], job["target"], job["job_key"])).fetchone()
            partial = json.loads(current["result_ids"] or "[]") if current else []
            store.update(job, "uncertain" if partial else "queued",
                         result_ids=partial or None,
                         error="Telegram rate limit during channel publish" if partial else None)
            raise
        except Exception:
            store.update(job, "uncertain", error="Channel publish outcome unknown; inspect target before retrying")
            logger.exception("Service channel publish outcome unknown category=%s ids=%s; not resent",
                             service, ids)
            return
    store.update(job, "sent", result_ids=result_ids)
    if result_ids:
        post_id = await asyncio.to_thread(
            service_posts.post_id_for, service, f"{channel.id}:{job['job_key']}")
        if post_id:
            store.mark_channel_published(
                service, post_id, f"{channel.id}:{job['job_key']}",
                min(message.date for message in messages), result_ids)
    logger.info("Indexed service=%s source=%s ids=%s media=%s published=%s",
                service, channel.id, ids, len(media), result_ids)


async def publish_channel_backfill(bot, target, store, service, item):
    row = await asyncio.to_thread(service_posts.channel_post, service, item["post_id"])
    if not row or not row["enabled"]:
        store.update_channel_post(service, item["post_id"], "skipped", error="Listing unavailable")
        return
    body = service_posts.clean_body(row["body"] or "")
    media = json.loads(row["media"]) if isinstance(row["media"], str) else (row["media"] or [])
    if not body and not media:
        store.update_channel_post(service, item["post_id"], "skipped", error="Empty listing")
        return
    store.update_channel_post(service, item["post_id"], "sending")
    try:
        result_ids = await publish_listing(
            bot, target, store, body, media,
            progress=lambda ids: store.update_channel_post(
                service, item["post_id"], "sending", result_ids=ids))
    except errors.FloodWaitError:
        current = store.connection.execute(
            "SELECT result_ids FROM service_channel_posts WHERE category=? AND post_id=?",
            (service, item["post_id"])).fetchone()
        partial = json.loads(current["result_ids"] or "[]") if current else []
        store.update_channel_post(
            service, item["post_id"], "uncertain" if partial else "queued",
            result_ids=partial or None,
            error="Telegram rate limit during channel publish" if partial else None)
        raise
    except Exception:
        store.update_channel_post(
            service, item["post_id"], "uncertain",
            error="Channel publish outcome unknown; inspect target before retrying")
        logger.exception("Service channel backfill outcome unknown category=%s id=%s; not resent",
                         service, item["post_id"])
        return
    store.update_channel_post(service, item["post_id"], "done", result_ids=result_ids)
    logger.info("Published service channel backfill category=%s id=%s result=%s",
                service, item["post_id"], result_ids)


async def recover_missing_caption(reader, channel, service, store):
    candidates = await asyncio.to_thread(service_posts.missing_caption_candidates, service)
    candidate = next((row for row in candidates if store.caption_due(channel.id, row["job_key"])), None)
    if candidate is None:
        return
    ids = json.loads(candidate["message_ids"]) if isinstance(candidate["message_ids"], str) else candidate["message_ids"]

    async def request(operation):
        try:
            return await store.request(operation)
        finally:
            store.postpone(CAPTION_REQUEST_SPACING)

    store.postpone(CAPTION_REQUEST_SPACING)
    try:
        messages = await request(lambda: reader.get_messages(channel, ids=ids))
        if len(messages) != len(ids) or any(message is None for message in messages):
            raise ValueError("Caption recovery source message is unavailable")
        if [message.id for message in messages] != ids:
            raise ValueError("Caption recovery source message order changed")
        if getattr(channel, "noforwards", False) or any(getattr(message, "noforwards", False) for message in messages):
            raise ValueError("Caption recovery source is protected")
        if any(message.date < service_posts.START_AT for message in messages):
            raise ValueError("Caption recovery source predates authorized start")
        if messages[0].grouped_id:
            complete = await request(lambda: complete_album(reader, channel, messages))
            if [message.id for message in complete] != ids:
                raise ValueError("Caption recovery album membership changed")
            messages = complete
        elif len(messages) != 1:
            raise ValueError("Caption recovery expected a single message")
        body = "\n\n".join(service_posts.clean_body(message.message, getattr(message, "entities", ()))
                           for message in messages if message.message).strip()
        if body and await asyncio.to_thread(service_posts.restore_missing_caption, service, candidate["id"],
                                            candidate["job_key"], ids, body):
            logger.info("Restored service caption category=%s id=%s", service, candidate["id"])
        store.mark_caption_check(channel.id, candidate["job_key"])
    except ValueError:
        store.mark_caption_check(channel.id, candidate["job_key"])
        raise


async def resolve_targets(bot, store):
    targets = {}
    publisher = await store.request(bot.get_me)
    for service, (_, username, expected_id) in service_posts.TARGETS.items():
        target = await store.request(lambda username=username: bot.get_entity(f"https://t.me/{username}"))
        if (not isinstance(target, types.Channel) or not target.broadcast
                or target.id != expected_id):
            raise ValueError(f"Service target @{username} identity changed")
        permissions = await store.request(lambda target=target: bot.get_permissions(target, publisher))
        if not permissions.is_admin or not permissions.post_messages:
            raise ValueError(f"Publisher has no post permission for @{username}")
        targets[service] = target
    return targets


async def service_worker(reader, directory, *, once=False, bot=None):
    with single_instance(directory, "service-ingest.lock"):
        store = ServiceStore(directory / "service-ingest.sqlite3")
        store.ensure_caption_checks()
        store.recover()
        store.recover_channel_publish()
        contexts = {}
        targets = {}
        ready = False

        async def heartbeat():
            while True:
                for service in service_posts.SOURCES:
                    record_worker_heartbeat(store.connection, f"service_{service}")
                await asyncio.sleep(30)

        health_task = asyncio.create_task(heartbeat(), name="service-feed-health")
        try:
            while True:
                for service, (_, username, expected_id) in service_posts.SOURCES.items():
                    try:
                        if not ready:
                            await asyncio.to_thread(service_posts.ensure_tables)
                            if bot is not None:
                                targets = await resolve_targets(bot, store)
                                logger.info(
                                    "Service channel publish READY: villas=@%s apartments=@%s rentals=@%s",
                                    service_posts.TARGETS["villas"][1],
                                    service_posts.TARGETS["apartments"][1],
                                    service_posts.TARGETS["rentals"][1])
                                if store.channel_publish_paused():
                                    logger.info("Service channel publish PAUSED")
                                for category in service_posts.SOURCES:
                                    rows = await asyncio.to_thread(
                                        service_posts.channel_backfill_rows, category)
                                    store.queue_channel_backfill(category, rows)
                                    logger.info(
                                        "Queued service channel backfill category=%s count=%s from=%s",
                                        category, len(rows),
                                        service_posts.CHANNEL_BACKFILL_START.isoformat())
                            ready = True
                        if service not in contexts:
                            channel = await store.request(lambda: reader.get_entity(f"https://t.me/{username}"))
                            if (not isinstance(channel, types.Channel) or not channel.broadcast
                                    or channel.id != expected_id or getattr(channel, "noforwards", False)):
                                raise ValueError(f"Service @{username} identity or content permission changed")
                            latest = await store.request(lambda: reader.get_messages(channel, limit=1))
                            store.initialize(channel.id, latest[0].id if latest else 0)
                            contexts[service] = channel
                        channel = contexts[service]
                        await scan(reader, channel, service, store, historical=False)
                        queued = store.connection.execute(
                            "SELECT COUNT(*) FROM jobs WHERE source=? AND target=? AND status='queued'",
                            (channel.id, service)).fetchone()[0]
                        if queued < 100:
                            await scan(reader, channel, service, store, historical=True)
                        job = store.pending(channel.id, service)
                        if job:
                            try:
                                await collect(reader, channel, service, store, job,
                                              bot=bot, target=targets.get(service))
                            except ValueError as error:
                                current = store.connection.execute(
                                    "SELECT status FROM jobs WHERE source=? AND target=? AND job_key=?",
                                    (job["source"], job["target"], job["job_key"])).fetchone()
                                if not current or current["status"] != "uncertain":
                                    store.update(job, "failed", error=str(error))
                                raise
                        elif (bot is not None and targets.get(service) is not None
                              and not store.channel_publish_paused()):
                            item = store.pending_channel_backfill(service)
                            if item:
                                await publish_channel_backfill(
                                    bot, targets[service], store, service, item)
                            else:
                                await recover_missing_caption(reader, channel, service, store)
                        else:
                            await recover_missing_caption(reader, channel, service, store)
                    except errors.FloodWaitError as error:
                        record_worker_failure(store.connection, f"service_{service}", error)
                        logger.warning("Service flood wait %s seconds; deadline persisted", error.seconds)
                        if once:
                            raise
                    except (errors.RPCError, OSError, ValueError, pymysql.MySQLError) as error:
                        record_worker_failure(store.connection, f"service_{service}", error)
                        logger.exception("Service collection failed category=%s; progress retained", service)
                        if once:
                            raise
                        store.postpone(30)
                if once:
                    return
                await asyncio.sleep(INTERVAL)
        finally:
            health_task.cancel()
            try:
                await health_task
            except asyncio.CancelledError:
                pass
            store.close()


async def run(directory, *, once=False):
    connection = sqlite3.connect((directory / "user.session").as_uri() + "?mode=ro", uri=True)
    try:
        saved = connection.execute("SELECT dc_id,server_address,port,auth_key FROM sessions").fetchone()
    finally:
        connection.close()
    if not saved:
        raise ValueError("Authorized channel reader session is missing")
    session = MemorySession()
    session.set_dc(*saved[:3])
    session.auth_key = AuthKey(saved[3])
    reader = TelegramClient(session, *credentials(), receive_updates=False, flood_sleep_threshold=0)
    load_dotenv(Path(__file__).with_name(".env"))
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN is missing from bot .env.")
    bot = TelegramClient(str(directory / "service-publisher"), *credentials())
    try:
        await reader.connect()
        if not await reader.is_user_authorized() or (await reader.get_me()).bot:
            raise ValueError("Service collection requires the existing authorized user reader")
        await bot.start(bot_token=token)
        if once:
            await service_worker(reader, directory, once=True, bot=bot)
        else:
            from movie_ingest import monitor_connection
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(monitor_connection(reader, "service reader"))
                tasks.create_task(service_worker(reader, directory, bot=bot))
    finally:
        await reader.disconnect()
        await bot.disconnect()


async def run_with_recovery(directory):
    from channel_sync import is_connection_failure
    while True:
        try:
            await run(directory)
        except (ConnectionError, TimeoutError, ExceptionGroup) as error:
            if not is_connection_failure(error):
                raise
            logger.exception("Service reader disconnected; reconnecting with progress retained")
            await asyncio.sleep(30)
        else:
            raise RuntimeError("Service collector stopped unexpectedly")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "once", "status"))
    args = parser.parse_args()
    directory = state_directory()
    directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(directory / "service-ingest.log", encoding="utf-8")])
    logging.getLogger("telethon").setLevel(logging.WARNING)
    if args.mode == "status":
        store = ServiceStore(directory / "service-ingest.sqlite3")
        try:
            for row in store.connection.execute("SELECT target,status,COUNT(*) AS total FROM jobs GROUP BY target,status"):
                print(dict(row))
        finally:
            store.close()
    else:
        asyncio.run(run(directory, once=True) if args.mode == "once" else run_with_recovery(directory))


if __name__ == "__main__":
    main()
