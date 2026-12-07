"""Index new model photo works without downloading media."""
import argparse
import asyncio
from datetime import timezone
import json
import logging
import math
import time

import pymysql
from PIL import Image
from telethon import errors, types

from adult_ingest import AdultStore, SourceValidationError, create_reader, scan
from channel_sync import complete_album, single_instance, state_directory
import model_photos
from service_posts import clean_body

logger = logging.getLogger(__name__)

REQUEST_INTERVAL = 20
FLOOD_COOLDOWN = 15 * 60
MAX_FLOOD_COOLDOWN = 60 * 60
SCAN_AFTER_JOBS = 5


class ModelStore(AdultStore):
    def __init__(self, path):
        super().__init__(path)
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS model_media_progress (
                message_id INTEGER PRIMARY KEY, media_id INTEGER NOT NULL, kind TEXT NOT NULL
            )
        """)
        self.connection.commit()

    def activate(self):
        if self.activation() is not None:
            return
        if self.cursor(model_photos.SOURCE_ID) is None:
            raise ValueError("Model photo source boundary is not initialized")
        with self.connection:
            self.connection.execute("INSERT INTO service_settings VALUES('activation_at',?)",
                                    (math.ceil(time.time()),))

    async def request(self, operation, *, context="scan"):
        while self.deadline() > time.time():
            await asyncio.sleep(min(30, self.deadline() - time.time()))
        self.postpone(REQUEST_INTERVAL)
        try:
            return await operation()
        except errors.FloodWaitError as error:
            with self.connection:
                row = self.connection.execute(
                    "SELECT value FROM service_settings WHERE key='flood_streak'").fetchone()
                streak = min(int(row[0]) + 1 if row else 1, 3)
                self.connection.execute(
                    "INSERT INTO service_settings VALUES('flood_streak',?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (streak,))
                cooldown = min(FLOOD_COOLDOWN * 2 ** (streak - 1), MAX_FLOOD_COOLDOWN)
                self.connection.execute(
                    "INSERT INTO service_settings VALUES('not_before',?)"
                    " ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)",
                    (time.time() + max(error.seconds + 60, cooldown),))
            logger.warning("Model photo rate limited during %s", context)
            raise
        finally:
            self.postpone(REQUEST_INTERVAL)

    def clear_flood_streak(self):
        with self.connection:
            self.connection.execute("DELETE FROM service_settings WHERE key='flood_streak'")

    def picture_ready(self, message_id, media_id, *, thumbnail_only=False):
        kind = "thumb" if thumbnail_only else "photo"
        row = self.connection.execute(
            "SELECT media_id,kind FROM model_media_progress WHERE message_id=?", (message_id,)).fetchone()
        if not row or row["media_id"] != media_id or row["kind"] != kind:
            return False
        suffixes = ("thumb",) if thumbnail_only else ("photo", "thumb")
        try:
            for suffix in suffixes:
                with Image.open(model_photos.image_path(f"{message_id}-{suffix}.jpg")) as image:
                    image.verify()
        except (OSError, ValueError):
            logger.warning("Cached model picture %s is unavailable or invalid; downloading again", message_id)
            return False
        return True

    def clear_pictures(self, ids):
        with self.connection:
            self.connection.executemany("DELETE FROM model_media_progress WHERE message_id=?",
                                        ((message_id,) for message_id in ids))


async def collect(reader, channel, store, job):
    state = store.cursor(model_photos.SOURCE_ID)
    activation = store.activation()
    if (channel.id != model_photos.SOURCE_ID or job["source"] != channel.id
            or job["is_backfill"] or state is None or activation is None):
        raise ValueError("Model photo job is not authorized for live collection")
    current = await store.request(lambda: reader.get_entity(channel), context="source validation")
    if current.id != channel.id or getattr(current, "noforwards", False):
        raise SourceValidationError("Model photo source identity or protection changed")
    ids = json.loads(job["message_ids"])
    messages = await store.request(lambda: reader.get_messages(channel, ids=ids), context="work lookup")
    if not messages or len(messages) != len(ids) or any(message is None for message in messages):
        raise ValueError("Model photo source message unavailable")
    complete = (await store.request(lambda: complete_album(reader, channel, messages), context="album validation")
                if messages[0].grouped_id else messages)
    if [message.id for message in complete] != ids:
        raise ValueError("Model photo album changed; not indexing partial work")
    if any(message.id <= state["boundary"] or message.date.timestamp() < activation for message in complete):
        raise ValueError("Model photo work precedes activation")
    if any(getattr(message, "noforwards", False) for message in complete):
        raise SourceValidationError("Model photo work is protected")
    media = []
    for message in complete:
        if message.photo:
            thumb = (f"{message.id}-thumb.jpg"
                     if store.picture_ready(message.id, message.photo.id) else None)
            media.append({"type": "photo", "message_id": message.id, "thumb": thumb})
        elif message.video:
            thumb = (f"{message.id}-thumb.jpg"
                     if store.picture_ready(message.id, message.video.id, thumbnail_only=True) else None)
            duration = next((int(item.duration) for item in message.video.attributes
                             if isinstance(item, types.DocumentAttributeVideo) and item.duration is not None), None)
            media.append({"type": "video", "message_id": message.id, "thumb": thumb, "duration": duration})
    if not media:
        store.update(job, "skipped", error="No photos or videos in model work")
        logger.info("Skipped text-only model work ids=%s", ids)
        return
    body = "\n\n".join(clean_body(message.message, getattr(message, "entities", ()))
                      for message in complete if message.message).strip()
    title = body.splitlines()[0][:255] if body else f"写真作品 {ids[0]}"
    published = min(message.date for message in complete).astimezone(timezone.utc).replace(tzinfo=None)
    await asyncio.to_thread(model_photos.save, ids[0], title, body, media, published)
    store.update(job, "sent")
    store.clear_pictures(ids)
    logger.info("Model work indexed message=%s photos=%s videos=%s", ids[0],
                sum(item["type"] == "photo" for item in media),
                sum(item["type"] == "video" for item in media))


async def process_turn(reader, channel, store, *, scan_due):
    job = store.pending(channel.id, "adult")
    if scan_due or job is None:
        await scan(reader, channel, store, include_photos=True)
        if job is None:
            job = store.pending(channel.id, "adult")
    if not job or not store.enabled():
        return False
    try:
        await collect(reader, channel, store, job)
        store.clear_flood_streak()
    except SourceValidationError:
        raise
    except ValueError as error:
        store.update(job, "failed", error=str(error))
        logger.exception("Model photo work requires review")
    return True


async def worker(directory):
    with single_instance(directory, "model-photo-ingest.lock"):
        store = ModelStore(directory / "model-photo-ingest.sqlite3")
        reader = None
        channel = None
        jobs_since_scan = 0
        try:
            await asyncio.to_thread(model_photos.ensure_tables)
            while True:
                if not store.enabled():
                    if reader and reader.is_connected():
                        await reader.disconnect()
                    channel = None
                    await asyncio.sleep(10)
                    continue
                try:
                    if reader is None:
                        reader = create_reader(directory)
                    if not reader.is_connected():
                        await store.request(reader.connect)
                        channel = None
                    if channel is None:
                        me = await store.request(reader.get_me)
                        if not me or me.bot:
                            raise SourceValidationError("Model collection requires an authorized user")
                        channel = await store.request(lambda: reader.get_entity(model_photos.SOURCE_USERNAME))
                        if (not isinstance(channel, types.Channel) or not channel.broadcast
                                or channel.id != model_photos.SOURCE_ID
                                or (channel.username or "").casefold() != model_photos.SOURCE_USERNAME.casefold()
                                or getattr(channel, "noforwards", False)):
                            raise SourceValidationError("Model source identity or protection changed")
                        if store.cursor(channel.id) is None:
                            latest = await store.request(lambda: reader.get_messages(channel, limit=1))
                            store.initialize(channel.id, latest[0].id if latest else 0)
                        store.activate()
                        logger.info("Model photo live collection ready activation=%s boundary=%s",
                                    store.activation(), store.cursor(channel.id)["boundary"])
                    scan_due = jobs_since_scan >= SCAN_AFTER_JOBS
                    if scan_due:
                        jobs_since_scan = 0
                    if await process_turn(reader, channel, store, scan_due=scan_due):
                        jobs_since_scan += 1
                    else:
                        await asyncio.sleep(60)
                except errors.FloodWaitError as error:
                    logger.warning("Model photo flood wait %s seconds; next request at %s",
                                   error.seconds, store.deadline())
                except SourceValidationError:
                    logger.exception("Model photo collection paused")
                    store.set_enabled(False)
                    channel = None
                except errors.RPCError as error:
                    logger.exception("Model photo Telegram request failed")
                    if error.code in (400, 401, 403, 406):
                        store.set_enabled(False)
                    channel = None
                    store.postpone(60)
                except (OSError, ValueError, pymysql.MySQLError):
                    logger.exception("Model photo collection failed; progress retained")
                    channel = None
                    store.postpone(30)
                await asyncio.sleep(5)
        finally:
            try:
                if reader:
                    await reader.disconnect()
            finally:
                store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "enable", "disable", "status"))
    args = parser.parse_args()
    directory = state_directory()
    directory.mkdir(parents=True, exist_ok=True)
    if args.action == "run":
        logging.basicConfig(filename=directory / "model-photo-ingest.log", encoding="utf-8",
                            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        logging.getLogger("telethon").setLevel(logging.WARNING)
        asyncio.run(worker(directory))
        return
    store = ModelStore(directory / "model-photo-ingest.sqlite3")
    try:
        if args.action != "status":
            store.set_enabled(args.action == "enable")
        state = store.cursor(model_photos.SOURCE_ID)
        print(f"enabled={store.enabled()} activation_at={store.activation()} not_before={store.deadline()}")
        if state:
            print(f"boundary={state['boundary']} live={state['live']}")
        for row in store.connection.execute("SELECT status,COUNT(*) AS total FROM jobs GROUP BY status"):
            print(f"{row['status']}: {row['total']}")
    finally:
        store.close()


if __name__ == "__main__":
    main()
