"""Index new model photo works without downloading or proxying video files."""
import argparse
import asyncio
from datetime import timezone
import io
import json
import logging
import math
import shutil
import time

import pymysql
from PIL import Image, ImageOps
from telethon import errors, types

from adult_ingest import AdultStore, SourceValidationError, create_reader, scan
from channel_sync import complete_album, single_instance, state_directory
import model_photos
from service_posts import clean_body

logger = logging.getLogger(__name__)


class ModelStore(AdultStore):
    def activate(self):
        if self.activation() is not None:
            return
        if self.cursor(model_photos.SOURCE_ID) is None:
            raise ValueError("Model photo source boundary is not initialized")
        with self.connection:
            self.connection.execute("INSERT INTO service_settings VALUES('activation_at',?)",
                                    (math.ceil(time.time()),))


def save_picture(data, message_id, *, thumbnail_only=False):
    if not data or len(data) > 20 * 1024 * 1024:
        raise ValueError("Model picture missing or exceeds 20 MB")
    root = model_photos.image_path(f"{message_id}-thumb.jpg").parent
    root.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(root).free < 1024 ** 3:
        raise OSError("Model picture storage requires 1 GB free disk reserve")
    with Image.open(io.BytesIO(data)) as original:
        normalized = ImageOps.exif_transpose(original).convert("RGB")
        for suffix, size in (("photo", 1920), ("thumb", 480)):
            if thumbnail_only and suffix == "photo":
                continue
            image = normalized.copy()
            image.thumbnail((size, size))
            path = model_photos.image_path(f"{message_id}-{suffix}.jpg")
            temporary = path.with_suffix(".part")
            try:
                image.save(temporary, format="JPEG", quality=85)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)


async def collect(reader, channel, store, job):
    state = store.cursor(model_photos.SOURCE_ID)
    activation = store.activation()
    if (channel.id != model_photos.SOURCE_ID or job["source"] != channel.id
            or job["is_backfill"] or state is None or activation is None):
        raise ValueError("Model photo job is not authorized for live collection")
    current = await store.request(lambda: reader.get_entity(channel))
    if current.id != channel.id or getattr(current, "noforwards", False):
        raise SourceValidationError("Model photo source identity or protection changed")
    ids = json.loads(job["message_ids"])
    messages = await store.request(lambda: reader.get_messages(channel, ids=ids))
    if not messages or len(messages) != len(ids) or any(message is None for message in messages):
        raise ValueError("Model photo source message unavailable")
    complete = (await store.request(lambda: complete_album(reader, channel, messages))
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
            data = await store.request(lambda: reader.download_media(message, file=bytes))
            await asyncio.to_thread(save_picture, data, message.id)
            media.append({"type": "photo", "message_id": message.id,
                          "file": f"{message.id}-photo.jpg", "thumb": f"{message.id}-thumb.jpg"})
        elif message.video:
            thumb = None
            sizes = [size for size in (message.video.thumbs or [])
                     if isinstance(size, (types.PhotoSize, types.PhotoSizeProgressive))]
            if sizes:
                size = min(sizes, key=lambda item: abs(max(item.w, item.h) - 480))
                data = await store.request(lambda: reader.download_media(message, file=bytes, thumb=size))
                await asyncio.to_thread(save_picture, data, message.id, thumbnail_only=True)
                thumb = f"{message.id}-thumb.jpg"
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
    logger.info("Model work indexed message=%s photos=%s videos=%s", ids[0],
                sum(item["type"] == "photo" for item in media),
                sum(item["type"] == "video" for item in media))


async def worker(directory):
    with single_instance(directory, "model-photo-ingest.lock"):
        store = ModelStore(directory / "model-photo-ingest.sqlite3")
        reader = None
        channel = None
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
                    await scan(reader, channel, store)
                    job = store.pending(channel.id, "adult")
                    if job and store.enabled():
                        try:
                            await collect(reader, channel, store, job)
                        except SourceValidationError:
                            raise
                        except ValueError as error:
                            store.update(job, "failed", error=str(error))
                            logger.exception("Model photo work requires review")
                except errors.FloodWaitError as error:
                    logger.warning("Model photo flood wait %s seconds; deadline retained", error.seconds)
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
