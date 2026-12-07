"""Read-only, rate-limited indexing of newly published adult videos."""
import asyncio
import argparse
from datetime import timezone
import io
import json
import logging
import math
import re
import shutil
import sqlite3
import time

import pymysql
from PIL import Image, ImageOps
from telethon import TelegramClient, errors, types
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession

import adult_catalog
from channel_sync import complete_album, credentials, single_instance, state_directory
from service_ingest import ServiceStore

logger = logging.getLogger(__name__)
SCAN_LIMIT = 50
DESTINATION = "adult"
TURN_INTERVAL = 3


class SourceValidationError(ValueError):
    pass


class AdultStore(ServiceStore):
    def enabled(self):
        row = self.connection.execute(
            "SELECT value FROM service_settings WHERE key='enabled'").fetchone()
        return bool(row and row[0] == 1)

    def set_enabled(self, enabled):
        with self.connection:
            self.connection.execute(
                "INSERT INTO service_settings VALUES('enabled',?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (int(enabled),))

    def activation(self):
        row = self.connection.execute(
            "SELECT value FROM service_settings WHERE key='activation_at'").fetchone()
        return row[0] if row else None

    def activate(self):
        if self.activation() is not None:
            return
        sources = {row[0] for row in self.connection.execute("SELECT source FROM service_progress")}
        if not set(adult_catalog.CATALOG_SOURCES).issubset(sources):
            raise ValueError("Not all adult source boundaries are initialized")
        with self.connection:
            self.connection.execute("INSERT INTO service_settings VALUES('activation_at',?)",
                                    (math.ceil(time.time()),))

    async def request(self, operation):
        while self.deadline() > time.time():
            await asyncio.sleep(min(30, self.deadline() - time.time()))
        try:
            return await operation()
        except errors.FloodWaitError as error:
            self.postpone(error.seconds + 60)
            raise


async def scan(reader, channel, store, *, include_photos=False):
    state = store.cursor(channel.id)
    activation = store.activation()
    if state is None or activation is None:
        raise ValueError("Adult collection has not been activated")
    options = {"limit": SCAN_LIMIT, "min_id": state["live"], "reverse": True}

    async def fetch():
        return [message async for message in reader.iter_messages(channel, **options)]

    messages = await store.request(fetch)
    groups = []
    for message in messages:
        if message.grouped_id and groups and groups[-1][0].grouped_id == message.grouped_id:
            groups[-1].append(message)
        else:
            groups.append([message])
    for index, group in enumerate(groups):
        if len(messages) == SCAN_LIMIT and index == len(groups) - 1:
            break
        if time.time() - max(message.date.timestamp() for message in group) < 10:
            return
        complete = (await store.request(lambda: complete_album(reader, channel, group))
                    if group[0].grouped_id
                    else sorted(group, key=lambda message: message.id))
        if time.time() - max(message.date.timestamp() for message in complete) < 10:
            return
        ids = [message.id for message in complete]
        if (any(message.video or (include_photos and message.photo) for message in complete)
                and all(message.id > state["boundary"] and message.date.timestamp() >= activation
                        for message in complete)):
            store.enqueue(channel.id, DESTINATION, ids, min(m.date.timestamp() for m in complete),
                          is_backfill=False)
        with store.connection:
            store.connection.execute(
                "UPDATE service_progress SET live=MAX(live,?) WHERE source=?", (max(ids), channel.id))


def title_for(messages, message_id):
    for message in messages:
        for line in (message.message or "").splitlines():
            line = re.sub(r"https?://\S+|(?<!\w)@\w+", "", line).strip()
            if line:
                return line[:255]
    return f"影片 {message_id}"


def save_cover(data, source_id, message_id):
    if not data or len(data) > 5 * 1024 * 1024:
        raise ValueError("Cover thumbnail missing or too large")
    path = adult_catalog.cover_path(message_id, source_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(path.parent).free < 1024 ** 3:
        raise OSError("Cover storage requires 1 GB free disk reserve")
    temporary = path.with_suffix(".part")
    try:
        with Image.open(io.BytesIO(data)) as original:
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.thumbnail((640, 640))
            image.save(temporary, format="JPEG", quality=85)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


async def collect(reader, channel, store, job):
    current = await store.request(lambda: reader.get_entity(channel))
    if current.id != channel.id or current.id not in adult_catalog.CATALOG_SOURCES or getattr(current, "noforwards", False):
        raise SourceValidationError("Source channel identity or permission changed")
    state = store.cursor(channel.id)
    activation = store.activation()
    if state is None or activation is None or job["source"] != channel.id or job["is_backfill"]:
        raise ValueError("Job is not authorized for live collection")
    ids = json.loads(job["message_ids"])
    messages = await store.request(lambda: reader.get_messages(channel, ids=ids))
    if len(messages) != len(ids) or any(
            message is None or not getattr(message, "date", None) for message in messages):
        raise ValueError("Source message unavailable; album not indexed")
    if getattr(channel, "noforwards", False) or any(getattr(m, "noforwards", False) for m in messages):
        raise ValueError("Source content is protected")
    complete = (await store.request(lambda: complete_album(reader, channel, messages))
                if messages[0].grouped_id else messages)
    if [m.id for m in complete] != ids:
        raise ValueError("Source album changed; manual inspection required")
    if any(m.id <= state["boundary"] or m.date.timestamp() < activation for m in complete):
        raise ValueError("Source message precedes adult collection activation")
    videos = [message for message in complete if message.video]
    if not videos:
        store.update(job, "skipped", error="No video in message group")
        return
    video = videos[0]
    photo = next((message for message in complete if message.photo), None)
    if photo:
        sizes = [size for size in photo.photo.sizes if isinstance(size, (types.PhotoSize, types.PhotoSizeProgressive))]
        if not sizes:
            raise ValueError("Source photo has no usable thumbnail")
        size = min(sizes, key=lambda item: abs(max(item.w, item.h) - 320))
        data = await store.request(lambda: reader.download_media(photo, file=bytes, thumb=size))
        await asyncio.to_thread(save_cover, data, channel.id, video.id)
    attributes = video.video.attributes
    duration = next((int(item.duration) for item in attributes
                     if isinstance(item, types.DocumentAttributeVideo)), None)
    published = video.date.astimezone(timezone.utc).replace(tzinfo=None)
    await asyncio.to_thread(adult_catalog.save, channel.id, video.id, title_for(complete, video.id),
                            duration, bool(photo), published)
    store.update(job, "sent")
    logger.info("Adult catalog indexed source=%s message=%s cover=%s", channel.id, video.id, bool(photo))


def create_reader(directory):
    with sqlite3.connect((directory / "user.session").as_uri() + "?mode=ro", uri=True) as db:
        saved = db.execute("SELECT dc_id,server_address,port,auth_key FROM sessions").fetchone()
    if not saved:
        raise ValueError("Authorized Telegram reader session is missing")
    session = MemorySession()
    session.set_dc(*saved[:3])
    session.auth_key = AuthKey(saved[3])
    return TelegramClient(session, *credentials(), receive_updates=False, flood_sleep_threshold=0)


async def process_source(reader, channel, store):
    job = store.pending(channel.id, DESTINATION)
    if job is None:
        await scan(reader, channel, store)
        job = store.pending(channel.id, DESTINATION)
    if not store.enabled():
        return
    if job:
        try:
            await collect(reader, channel, store, job)
        except SourceValidationError:
            raise
        except ValueError as exc:
            store.update(job, "failed", error=str(exc))
            logger.warning("Adult catalog job requires review: %s", exc)


async def worker(directory):
    with single_instance(directory, "adult-ingest.lock"):
        store = AdultStore(directory / "adult-live-ingest.sqlite3")
        reader = None
        channels = {}
        ready = False
        authorized = False
        turn = 0
        try:
            while True:
                try:
                    if not store.enabled():
                        if reader is not None and reader.is_connected():
                            await reader.disconnect()
                        channels.clear()
                        authorized = False
                        await asyncio.sleep(10)
                        continue
                    if reader is None:
                        reader = create_reader(directory)
                    if not ready:
                        await asyncio.to_thread(adult_catalog.ensure_tables)
                        ready = True
                    if not reader.is_connected():
                        await store.request(reader.connect)
                        authorized = False
                        channels.clear()
                    if not authorized:
                        if not await store.request(reader.is_user_authorized):
                            raise ValueError("Telegram reader session is not authorized")
                        me = await store.request(reader.get_me)
                        if not me or me.bot:
                            raise ValueError("Telegram reader must be a user account")
                        authorized = True
                    sources = list(adult_catalog.CATALOG_SOURCES.items())
                    source_id, (_, username) = sources[turn % len(sources)]
                    turn += 1
                    if source_id not in channels:
                        channel = await store.request(lambda: reader.get_entity(username))
                        if (not isinstance(channel, types.Channel) or not channel.broadcast
                                or channel.id != source_id
                                or (channel.username or "").casefold() != username.casefold()
                                or getattr(channel, "noforwards", False)):
                            raise SourceValidationError(f"Source @{username} identity or permission changed")
                        if store.cursor(source_id) is None:
                            latest = await store.request(lambda: reader.get_messages(channel, limit=1))
                            store.initialize(source_id, latest[0].id if latest else 0)
                        channels[source_id] = channel
                        logger.info("Adult source ready: @%s", username)
                    if not store.enabled():
                        continue
                    if store.activation() is None:
                        if len(channels) != len(sources):
                            await asyncio.sleep(TURN_INTERVAL)
                            continue
                        store.activate()
                        logger.warning("Adult live collection activated for %s sources", len(channels))
                    await process_source(reader, channels[source_id], store)
                except errors.FloodWaitError as exc:
                    logger.warning("Adult catalog flood wait: %s seconds", exc.seconds)
                except SourceValidationError:
                    logger.exception("Adult source requires inspection; collection paused")
                    store.set_enabled(False)
                except errors.RPCError as exc:
                    if exc.code in (400, 401, 403):
                        logger.exception("Adult source rejected access; collection paused")
                        store.set_enabled(False)
                    else:
                        logger.exception("Adult catalog connection failed; progress retained")
                        channels.clear()
                        store.postpone(30)
                except (OSError, ValueError, pymysql.MySQLError):
                    logger.exception("Adult catalog collection failed; progress retained")
                    channels.clear()
                    store.postpone(30)
                await asyncio.sleep(TURN_INTERVAL)
        finally:
            try:
                if reader is not None:
                    await reader.disconnect()
            finally:
                store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manage adult live-only collection")
    parser.add_argument("mode", choices=("run", "enable", "disable", "status"))
    args = parser.parse_args()
    if args.mode == "run":
        directory = state_directory()
        directory.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=directory / "adult-live-ingest.log", encoding="utf-8",
                            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        logging.getLogger("telethon").setLevel(logging.WARNING)
        asyncio.run(worker(directory))
        raise SystemExit(0)
    store = AdultStore(state_directory() / "adult-live-ingest.sqlite3")
    try:
        if args.mode != "status":
            store.set_enabled(args.mode == "enable")
        print(f"enabled={store.enabled()} activation_at={store.activation()}")
    finally:
        store.close()
