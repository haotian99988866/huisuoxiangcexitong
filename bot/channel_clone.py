"""Copy published news and check notices into destination groups with local buttons."""
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import tempfile

from telethon import Button, errors, types

from channel_sync import complete_album, single_instance
from operations_health import record_worker_failure, record_worker_heartbeat
from service_ingest import ServiceStore


logger = logging.getLogger(__name__)
INTERVAL = 5
SCAN_LIMIT = 50
NEWS_SOURCE_ID = 2402734271
NEWS_TARGET_ID = 5904427825
CHECK_SOURCE_ID = 2346364939
CHECK_TARGET_ID = 5863266410
ROUTES = (
    {
        "name": "news",
        "source_username": "haotiancm99988866",
        "source_id": NEWS_SOURCE_ID,
        "target_username": "zeruidny101",
        "target_id": NEWS_TARGET_ID,
        "queue": "clone_news",
        "buttons": (
            (("泽锐外送", "https://t.me/xizerui99"), ("查车/查护照", "https://t.me/zeruicc101")),
            (("联系泽锐秒安排/查看更多", "https://t.me/xizerui"),),
        ),
    },
    {
        "name": "check",
        "source_username": "haotianxp999888666",
        "source_id": CHECK_SOURCE_ID,
        "target_username": "zeruicc101",
        "target_id": CHECK_TARGET_ID,
        "queue": "clone_check",
        "buttons": (
            (("泽锐外送", "https://t.me/xizerui99"), ("东南亚大事件", "https://t.me/zeruidny101")),
            (("联系泽锐秒安排/查看更多", "https://t.me/xizerui"),),
        ),
    },
)


def route_buttons(route):
    return [[Button.url(text, url) for text, url in row] for row in route["buttons"]]


def text_buttons(route, text):
    return route_buttons(route) if (text or "").strip() else None


class CloneStore(ServiceStore):
    def __init__(self, path):
        super().__init__(path)
        self.connection.execute("""CREATE TABLE IF NOT EXISTS clone_map (
            source INTEGER NOT NULL, source_id INTEGER NOT NULL, target_id INTEGER NOT NULL,
            PRIMARY KEY (source, source_id)
        )""")
        self.connection.commit()

    def initialize_live(self, source, latest):
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO service_progress(source,boundary,history,live,complete)"
                " VALUES(?,?,?,?,1)",
                (source, latest, latest, latest))

    def remember(self, source, source_ids, target_ids):
        with self.connection:
            self.connection.executemany(
                "INSERT OR REPLACE INTO clone_map(source,source_id,target_id) VALUES(?,?,?)",
                ((source, source_id, target_id)
                 for source_id, target_id in zip(source_ids, target_ids)))

    def cloned_id(self, source, source_id):
        row = self.connection.execute(
            "SELECT target_id FROM clone_map WHERE source=? AND source_id=?",
            (source, source_id)).fetchone()
        return row[0] if row else None


def supported_media(message):
    media = getattr(message, "media", None)
    if not media or isinstance(media, types.MessageMediaWebPage):
        return False
    return bool(
        getattr(message, "photo", None) or getattr(message, "video", None)
        or getattr(message, "gif", None) or getattr(message, "document", None)
        or isinstance(media, (types.MessageMediaGeo, types.MessageMediaVenue))
    )


async def resolve_route(reader, bot, route, store):
    source = await store.request(lambda: reader.get_entity(f"https://t.me/{route['source_username']}"))
    if (getattr(source, "id", None) != route["source_id"]
            or not getattr(source, "broadcast", False)
            or getattr(source, "noforwards", False)):
        raise ValueError(f"Clone source @{route['source_username']} identity or permission changed")
    target = await store.request(lambda: bot.get_entity(f"https://t.me/{route['target_username']}"))
    if getattr(target, "id", None) != route["target_id"] or not getattr(target, "megagroup", False):
        raise ValueError(f"Clone target @{route['target_username']} identity changed")
    publisher = await store.request(bot.get_me)
    permissions = await store.request(lambda: bot.get_permissions(target, publisher))
    if not permissions.is_admin:
        raise ValueError(f"Publisher is not an administrator of @{route['target_username']}")
    latest = await store.request(lambda: reader.get_messages(source, limit=1))
    store.initialize_live(source.id, latest[0].id if latest else 0)
    return source, target


async def scan(reader, source, store, route):
    state = store.cursor(source.id)
    messages = await store.request(lambda: _collect(reader, source, state["live"]))
    groups = []
    for message in messages:
        if message.grouped_id and groups and groups[-1][0].grouped_id == message.grouped_id:
            groups[-1].append(message)
        else:
            groups.append([message])
    for index, group in enumerate(groups):
        if len(messages) == SCAN_LIMIT and index == len(groups) - 1:
            break
        if (datetime.now(timezone.utc) - group[-1].date).total_seconds() < 10:
            return
        complete = (await store.request(lambda: complete_album(reader, source, group))
                    if group[0].grouped_id else group)
        if (datetime.now(timezone.utc) - complete[-1].date).total_seconds() < 10:
            return
        store.enqueue(source.id, route["queue"], [message.id for message in complete],
                      min(message.date for message in complete).timestamp())
        with store.connection:
            store.connection.execute(
                "UPDATE service_progress SET live=MAX(live,?) WHERE source=?",
                (complete[-1].id, source.id))


async def _collect(reader, source, min_id):
    return [message async for message in reader.iter_messages(source, min_id=min_id, reverse=True,
                                                              limit=SCAN_LIMIT)]


def map_media(message):
    media = message.media
    geo = media.geo if isinstance(media, (types.MessageMediaGeo, types.MessageMediaVenue)) else None
    if not isinstance(geo, types.GeoPoint):
        raise ValueError("Clone map coordinates are unavailable")
    return types.InputMediaGeoPoint(types.InputGeoPoint(lat=geo.lat, long=geo.long))


async def download_media(reader, store, messages, directory):
    paths = []
    for message in messages:
        path = await store.request(
            lambda message=message: reader.download_media(message, file=str(Path(directory)) + os.sep))
        if not path:
            raise ValueError("Clone media download failed")
        paths.append(path)
    return paths


def reply_target(store, source_id, messages):
    reply_ids = {message.reply_to.reply_to_msg_id for message in messages
                 if getattr(message, "reply_to", None) and message.reply_to.reply_to_msg_id
                 and not getattr(message.reply_to, "reply_to_peer_id", None)}
    if len(reply_ids) != 1:
        return None
    return store.cloned_id(source_id, next(iter(reply_ids)))


async def publish(reader, bot, source, target, store, route, job):
    ids = json.loads(job["message_ids"])
    messages = await store.request(lambda: reader.get_messages(source, ids=ids))
    if not messages or len(messages) != len(ids) or any(message is None for message in messages):
        raise ValueError("Clone source message is unavailable")
    if any(getattr(message, "noforwards", False) for message in messages):
        raise ValueError("Protected clone source message")
    complete = (await store.request(lambda: complete_album(reader, source, messages))
                if messages[0].grouped_id else messages)
    if [message.id for message in complete] != ids:
        raise ValueError("Clone album membership changed; inspect manually")
    if any(getattr(message, "action", None) for message in complete):
        store.update(job, "skipped", error="Service message")
        return
    media_messages = [message for message in complete if supported_media(message)]
    unsupported = [message for message in complete
                   if message.media and not isinstance(message.media, types.MessageMediaWebPage)
                   and not supported_media(message)]
    if unsupported:
        store.update(job, "skipped", error="Unsupported clone media")
        return
    if media_messages and len(media_messages) != len(complete):
        raise ValueError("Mixed text and media clone job")
    reply_to = reply_target(store, source.id, complete)
    store.update(job, "sending")
    result_ids = []
    if media_messages:
        if any(isinstance(message.media, (types.MessageMediaGeo, types.MessageMediaVenue))
               for message in media_messages):
            if len(media_messages) != 1:
                raise ValueError("Map clone must be a single message")
            map_text = media_messages[0].message or ""
            sent = await store.request(lambda: bot.send_file(
                target, map_media(media_messages[0]), reply_to=reply_to,
                buttons=text_buttons(route, map_text)))
            result_ids.append(sent.id)
        else:
            captions = [message.message or "" for message in media_messages]
            entities = [message.entities or [] for message in media_messages]
            with tempfile.TemporaryDirectory(prefix="clone-", dir=store_directory(store)) as temporary:
                paths = await download_media(reader, store, media_messages, temporary)
                if len(paths) == 1:
                    sent = await store.request(lambda: bot.send_file(
                        target, paths[0], caption=captions[0], parse_mode=None,
                        formatting_entities=entities[0] or None, reply_to=reply_to,
                        buttons=text_buttons(route, captions[0])))
                    sent = [sent]
                else:
                    sent = await store.request(lambda: bot.send_file(
                        target, paths, caption=captions, parse_mode=None, reply_to=reply_to))
                    sent = sent if isinstance(sent, list) else [sent]
            result_ids.extend(message.id for message in sent)
    else:
        texts = [message.message or "" for message in complete if message.message]
        if not texts:
            store.update(job, "skipped", error="No cloneable text or media")
            return
        body = "\n\n".join(texts)
        sent = await store.request(lambda: bot.send_message(
            target, body, parse_mode=None, link_preview=False,
            formatting_entities=(complete[0].entities or None) if len(complete) == 1 else None,
            reply_to=reply_to, buttons=text_buttons(route, body)))
        result_ids.append(sent.id)
    store.remember(
        source.id,
        ids if len(ids) == len(result_ids) else [ids[-1]],
        result_ids if len(ids) == len(result_ids) else [result_ids[-1]])
    store.update(job, "sent", result_ids=result_ids)
    logger.info("Cloned %s source=%s ids=%s", route["name"], source.id, ids)


def store_directory(store):
    row = store.connection.execute("PRAGMA database_list").fetchone()
    return str(Path(row[2]).parent) if row and row[2] else tempfile.gettempdir()


async def worker(reader, bot, directory):
    with single_instance(directory, "channel-clone.lock"):
        store = CloneStore(directory / "channel-clone.sqlite3")
        store.recover()
        try:
            contexts = []
            for route in ROUTES:
                source, target = await resolve_route(reader, bot, route, store)
                contexts.append((route, source, target))
            logger.info(
                "CHANNEL CLONE READY: @%s -> @%s; @%s -> @%s; destination buttons; live only",
                ROUTES[0]["source_username"], ROUTES[0]["target_username"],
                ROUTES[1]["source_username"], ROUTES[1]["target_username"])
            while True:
                record_worker_heartbeat(store.connection, "channel_clone")
                try:
                    for route, source, target in contexts:
                        await scan(reader, source, store, route)
                        job = store.pending(source.id, route["queue"])
                        if job:
                            try:
                                await publish(reader, bot, source, target, store, route, job)
                            except errors.FloodWaitError as error:
                                row = store.connection.execute(
                                    "SELECT result_ids FROM jobs WHERE source=? AND target=? AND job_key=?",
                                    (job["source"], job["target"], job["job_key"])).fetchone()
                                partial = json.loads(row["result_ids"] or "[]")
                                store.update(job, "uncertain" if partial else "queued",
                                             result_ids=partial or None,
                                             error="Flood wait after partial send" if partial else "Flood wait")
                                raise
                            except (errors.RPCError, OSError, ValueError) as error:
                                row = store.connection.execute(
                                    "SELECT status,result_ids FROM jobs WHERE source=? AND target=? AND job_key=?",
                                    (job["source"], job["target"], job["job_key"])).fetchone()
                                status = "uncertain" if row["status"] == "sending" else "failed"
                                store.update(job, status,
                                             result_ids=json.loads(row["result_ids"] or "[]") or None,
                                             error=str(error))
                                raise
                except errors.FloodWaitError as error:
                    record_worker_failure(store.connection, "channel_clone", error)
                    logger.warning("Channel clone flood wait %s seconds; deadline retained", error.seconds)
                except (errors.RPCError, OSError, ValueError) as error:
                    record_worker_failure(store.connection, "channel_clone", error)
                    logger.exception("Channel clone worker failed; progress retained")
                    store.postpone(30)
                await asyncio.sleep(INTERVAL)
        finally:
            store.close()
