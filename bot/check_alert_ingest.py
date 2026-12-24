"""Collect and publish authorized vehicle and document check notices."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import time

import pymysql
from telethon import Button, errors, functions, types

import check_alerts
from announcements import map_coordinates
from channel_sync import complete_album, download_post_media, single_instance, split_telegram_text
from channel_sync_clean import extract_map_urls, is_news_advertisement
from operations_health import record_worker_failure, record_worker_heartbeat
from link_registry import url as link_url
from post_navigation import MAIN_LAYOUT, button_rows
from service_ingest import ServiceStore


logger = logging.getLogger(__name__)
SOURCE_ID = 4499206856
TARGET_ID = 2346364939
QUEUE = "check_alerts"
INTERVAL = 5
SCAN_LIMIT = 50
BUTTON_EDIT_INTERVAL = 60
MAP_FIRST_REPLY_ID = 0


def navigation_buttons():
    channel_keys = {"delivery.menu": "delivery.home", "venue.menu": "venue.home"}
    return [[Button.url(text, link_url(channel_keys[key]) if key in channel_keys else url,
                        style=style)
             for (key, _, _), (text, url, _, style) in zip(layout, row)]
            for layout, row in zip(MAIN_LAYOUT[1:], button_rows()[1:])]


def prepare_navigation(store):
    with store.connection:
        store.connection.execute("""CREATE TABLE IF NOT EXISTS check_alert_navigation (
            job_key TEXT PRIMARY KEY, message_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued', error TEXT
        )""")
        store.connection.execute(
            "UPDATE check_alert_navigation SET status='uncertain',error='Interrupted during edit; inspect manually'"
            " WHERE status='editing'")


def queue_navigation(store, source):
    rows = store.connection.execute(
        "SELECT job_key,result_ids FROM jobs WHERE source=? AND target=? AND status='indexed'",
        (source, QUEUE)).fetchall()
    with store.connection:
        for row in rows:
            ids = json.loads(row["result_ids"] or "[]")
            if not ids:
                raise ValueError(f"Indexed notice {row['job_key']} has no target message")
            store.connection.execute(
                "INSERT OR IGNORE INTO check_alert_navigation(job_key,message_id) VALUES(?,?)",
                (row["job_key"], ids[-1]))


def navigation_matches(markup):
    if not markup or len(markup.rows) != len(button_rows()) - 1:
        return False
    expected = navigation_buttons()
    for row, expected_row in zip(markup.rows, expected):
        if len(row.buttons) != len(expected_row):
            return False
        for button, wanted in zip(row.buttons, expected_row):
            if button.text != wanted.text or getattr(getattr(button, "type", None), "url", None) != wanted.type.url:
                return False
            style = getattr(button, "style", None)
            if not style or any(
                bool(getattr(style, name, False)) != bool(getattr(wanted.style, name, False))
                for name in ("bg_primary", "bg_success", "bg_danger")
            ) or getattr(style, "icon", None) != getattr(wanted.style, "icon", None):
                return False
    return True


def media_identity(media):
    if isinstance(media, types.MessageMediaPhoto):
        if getattr(media.photo, "id", None) is not None:
            return "photo", media.photo.id
    if isinstance(media, types.MessageMediaDocument):
        if getattr(media.document, "id", None) is not None:
            return "document", media.document.id
    return media.to_dict() if media else None


async def update_navigation(bot, target, store, job):
    message = await store.request(lambda: bot.get_messages(target, ids=job["message_id"]))
    if not message or message.grouped_id or message.fwd_from:
        status, error = "skipped", "Message missing, forwarded, or part of an album"
    elif navigation_matches(message.reply_markup):
        status, error = "done", None
    elif message.reply_markup:
        status, error = "skipped", "Existing buttons require manual review"
    else:
        with store.connection:
            store.connection.execute(
                "UPDATE check_alert_navigation SET status='editing',error=NULL WHERE job_key=?",
                (job["job_key"],))
            store.connection.execute(
                "INSERT INTO service_settings VALUES('navigation_not_before',?)"
                " ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)",
                (time.time() + BUTTON_EDIT_INTERVAL,))
        try:
            request = functions.messages.EditMessageRequest(
                peer=await bot.get_input_entity(target), id=message.id,
                reply_markup=bot.build_reply_markup(navigation_buttons()))
            await store.request(lambda: bot(request))
            updated = await store.request(lambda: bot.get_messages(target, ids=message.id))
            before_entities = [entity.to_dict() for entity in message.entities or []]
            after_entities = [entity.to_dict() for entity in updated.entities or []] if updated else []
            before_media = media_identity(message.media)
            after_media = media_identity(updated.media) if updated else None
            if (not updated or updated.message != message.message or before_entities != after_entities
                    or before_media != after_media or not navigation_matches(updated.reply_markup)):
                status, error = "uncertain", "Edited message or buttons could not be verified"
            else:
                status, error = "done", None
        except errors.FloodWaitError:
            with store.connection:
                store.connection.execute(
                    "UPDATE check_alert_navigation SET status='queued',error='Telegram flood wait' WHERE job_key=?",
                    (job["job_key"],))
            raise
        except (errors.RPCError, OSError, ValueError) as exc:
            status = "uncertain"
            error = f"{type(exc).__name__}: {exc}"
            logger.exception("Check notice navigation update %s failed", job["message_id"])
    with store.connection:
        store.connection.execute(
            "UPDATE check_alert_navigation SET status=?,error=? WHERE job_key=?",
            (status, error, job["job_key"]))
    logger.info("Check notice navigation %s: %s", job["message_id"], status)


def prepare_maps(store):
    with store.connection:
        store.connection.execute("""CREATE TABLE IF NOT EXISTS check_alert_maps (
            job_key TEXT NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL,
            reply_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
            result_id INTEGER, error TEXT,
            PRIMARY KEY(job_key,latitude,longitude)
        )""")
        store.connection.execute(
            "CREATE TABLE IF NOT EXISTS check_alert_map_scans (job_key TEXT PRIMARY KEY)")
        store.connection.execute(
            "UPDATE check_alert_maps SET status='uncertain',error='Interrupted during map send; inspect target manually'"
            " WHERE status='sending'")
        store.connection.execute(
            "UPDATE check_alert_maps SET status='uncertain',"
            "error='Interrupted after map-first send; inspect target manually' "
            "WHERE reply_id=? AND status='queued' AND job_key IN "
            "(SELECT job_key FROM jobs WHERE target=? AND status='uncertain')",
            (MAP_FIRST_REPLY_ID, QUEUE),
        )


def enqueue_maps(store, job, body, result_ids, *, before_notice=False):
    if not result_ids and not before_notice:
        raise ValueError("Published notice has no target message ID")
    coordinates = sorted({
        point for url in extract_map_urls(body)
        if (point := map_coordinates(url)) is not None
    })
    reply_id = result_ids[0] if result_ids else MAP_FIRST_REPLY_ID
    with store.connection:
        store.connection.executemany(
            "INSERT OR IGNORE INTO check_alert_maps(job_key,latitude,longitude,reply_id) VALUES(?,?,?,?)",
            ((job["job_key"], lat, lon, reply_id) for lat, lon in coordinates))
        store.connection.execute(
            "INSERT OR IGNORE INTO check_alert_map_scans(job_key) VALUES(?)", (job["job_key"],))


async def restore_maps(store, source):
    jobs = store.connection.execute(
        "SELECT jobs.* FROM jobs LEFT JOIN check_alert_map_scans AS scans ON scans.job_key=jobs.job_key"
        " WHERE jobs.source=? AND jobs.target=? AND jobs.status='indexed' AND scans.job_key IS NULL",
        (source.id, QUEUE)).fetchall()
    for job in jobs:
        body = await asyncio.to_thread(check_alerts.indexed_body, f"{source.id}:{job['job_key']}")
        enqueue_maps(store, job, body, json.loads(job["result_ids"] or "[]"))


async def publish_map(bot, target, store, job):
    key = (job["job_key"], job["latitude"], job["longitude"])
    with store.connection:
        store.connection.execute(
            "UPDATE check_alert_maps SET status='sending',error=NULL"
            " WHERE job_key=? AND latitude=? AND longitude=?", key)
    point = types.InputMediaGeoPoint(types.InputGeoPoint(lat=job["latitude"], long=job["longitude"]))
    try:
        send_options = (
            {"reply_to": job["reply_id"]}
            if job["reply_id"] != MAP_FIRST_REPLY_ID else {}
        )
        sent = await store.request(lambda: bot.send_file(target, point, **send_options))
    except errors.FloodWaitError:
        with store.connection:
            store.connection.execute(
                "UPDATE check_alert_maps SET status='queued',error='Telegram flood wait'"
                " WHERE job_key=? AND latitude=? AND longitude=?", key)
        raise
    except (errors.RPCError, OSError, ValueError) as error:
        with store.connection:
            store.connection.execute(
                "UPDATE check_alert_maps SET status='uncertain',error=?"
                " WHERE job_key=? AND latitude=? AND longitude=?", (str(error), *key))
        raise
    with store.connection:
        store.connection.execute(
            "UPDATE check_alert_maps SET status='sent',result_id=?,error=NULL"
            " WHERE job_key=? AND latitude=? AND longitude=?", (sent.id, *key))
    logger.info("Published map for check notice job=%s reply_to=%s", job["job_key"],
                job["reply_id"] or None)
    return sent.id


def mark_queued_map_first_uncertain(store, job):
    with store.connection:
        store.connection.execute(
            "UPDATE check_alert_maps SET status='uncertain',"
            "error='Notice send is uncertain; inspect target manually' "
            "WHERE job_key=? AND reply_id=? AND status='queued'",
            (job["job_key"], MAP_FIRST_REPLY_ID),
        )


async def scan(reader, source, store, historical):
    state = store.cursor(source.id)
    if historical and state["complete"]:
        return
    options = {"limit": SCAN_LIMIT, "reverse": True,
               "min_id": state["history"] if historical else state["live"]}
    if historical:
        options["max_id"] = state["boundary"] + 1
        if not state["history"]:
            options["offset_date"] = check_alerts.START_AT - timedelta(seconds=1)

    async def fetch():
        return [message async for message in reader.iter_messages(source, **options)]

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
        if (datetime.now(timezone.utc) - group[-1].date).total_seconds() < 10:
            return
        complete = await store.request(lambda: complete_album(reader, source, group)) if group[0].grouped_id else group
        if (datetime.now(timezone.utc) - complete[-1].date).total_seconds() < 10:
            return
        if all(message.date >= check_alerts.START_AT for message in complete):
            store.enqueue(source.id, QUEUE, [message.id for message in complete],
                          min(message.date for message in complete).timestamp(), is_backfill=historical)
        column = "history" if historical else "live"
        with store.connection:
            store.connection.execute(
                f"UPDATE service_progress SET {column}=MAX({column},?) WHERE source=?",
                (complete[-1].id, source.id))
    if historical and len(messages) < SCAN_LIMIT:
        with store.connection:
            store.connection.execute("UPDATE service_progress SET complete=1 WHERE source=?", (source.id,))


async def reply_map(reader, source, messages, store):
    reply_ids = {message.reply_to.reply_to_msg_id for message in messages
                 if message.reply_to and message.reply_to.reply_to_msg_id
                 and not message.reply_to.reply_to_peer_id}
    if len(reply_ids) != 1:
        return ""
    parent = await store.request(lambda: reader.get_messages(source, ids=next(iter(reply_ids))))
    if not parent or parent.noforwards or parent.date < check_alerts.START_AT:
        return ""
    if not isinstance(parent.media, (types.MessageMediaGeo, types.MessageMediaVenue)):
        return ""
    geo = parent.media.geo
    if not isinstance(geo, types.GeoPoint) or not (-90 <= geo.lat <= 90 and -180 <= geo.long <= 180):
        return ""
    return f"https://maps.google.com/maps?q={geo.lat},{geo.long}"


async def publish(reader, bot, source, target, store, job):
    current = await store.request(lambda: reader.get_entity(source))
    if current.id != SOURCE_ID or getattr(current, "noforwards", False):
        raise ValueError("Source identity or content permission changed")
    ids = json.loads(job["message_ids"])
    messages = await store.request(lambda: reader.get_messages(source, ids=ids))
    if not messages or len(messages) != len(ids) or any(message is None for message in messages):
        raise ValueError("Source message is unavailable")
    if any(message.noforwards or message.date < check_alerts.START_AT for message in messages):
        raise ValueError("Protected or out-of-range source message")
    complete = await store.request(lambda: complete_album(reader, source, messages)) if messages[0].grouped_id else messages
    if [message.id for message in complete] != ids:
        raise ValueError("Album membership changed; inspect manually")
    text = "\n\n".join(message.message for message in messages if message.message)
    if not check_alerts.relevant(text) or any(is_news_advertisement(message.message) for message in messages):
        store.update(job, "skipped", error="Not a check notice or is an advertisement")
        return
    body = "\n\n".join(check_alerts.clean_body(message.message, message.entities)
                       for message in messages if message.message).strip()
    if not body:
        raise ValueError("No notice text remains after contact cleanup")
    mapping = await reply_map(reader, source, messages, store)
    if mapping:
        body += "\n\n" + mapping
    media_messages = [message for message in messages if message.media
                      and not isinstance(message.media, types.MessageMediaWebPage)]
    if any(not (message.photo or message.video or message.gif) for message in media_messages):
        raise ValueError("Unsupported notice media; inspect manually")
    media = await download_post_media(reader, media_messages, source.id, check_alerts.local_media_path,
                                      request=store.request)
    published = min(message.date for message in messages)
    key = f"{source.id}:{job['job_key']}"
    await asyncio.to_thread(check_alerts.save, key, ids, body, media, published)
    local_time = published.astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M")
    label = "【历史补录】" if job["is_backfill"] else "【查车／查证件提醒】"
    display = f"{label}\n来源发布时间：{local_time}（柬埔寨时间）\n\n{body}"
    paths = [str(check_alerts.local_media_path(item["filename"])) for item in media]
    separate_text = len(paths) > 1 or len(display.encode("utf-16-le")) // 2 > 1024
    store.update(job, "sending")
    result_ids = []
    enqueue_maps(store, job, body, result_ids, before_notice=True)
    map_rows = store.connection.execute(
        "SELECT * FROM check_alert_maps WHERE job_key=? AND reply_id=? ORDER BY rowid",
        (job["job_key"], MAP_FIRST_REPLY_ID),
    ).fetchall()
    for map_job in map_rows:
        if map_job["status"] == "queued":
            map_id = await publish_map(bot, target, store, map_job)
        elif map_job["status"] == "sent":
            map_id = map_job["result_id"]
        else:
            raise ValueError("Map send is uncertain; inspect target before retrying")
        if not map_id:
            raise ValueError("Map send completed without a Telegram message ID")
        result_ids.append(map_id)
        store.update(job, "sending", result_ids=result_ids)
    text_reply_id = result_ids[-1] if result_ids else None
    if paths:
        captions = [display if not separate_text and index == 0 else "" for index in range(len(paths))]
        options = {"buttons": navigation_buttons()} if len(paths) == 1 and not separate_text else {}
        if text_reply_id:
            options["reply_to"] = text_reply_id
        sent = await store.request(lambda: bot.send_file(
            target, paths if len(paths) > 1 else paths[0],
            caption=captions if len(paths) > 1 else captions[0], parse_mode=None, **options))
        sent = sent if isinstance(sent, list) else [sent]
        result_ids.extend(message.id for message in sent)
        store.update(job, "sending", result_ids=result_ids)
        if len(paths) == 1:
            text_reply_id = sent[0].id
    if not paths or separate_text:
        parts = split_telegram_text(display)
        for index, part in enumerate(parts):
            sent = await store.request(lambda: bot.send_message(
                target, part, parse_mode=None, link_preview=False,
                reply_to=text_reply_id,
                buttons=navigation_buttons() if index == len(parts) - 1 else None))
            result_ids.append(sent.id)
            store.update(job, "sending", result_ids=result_ids)
    store.update(job, "sent", result_ids=result_ids)
    await asyncio.to_thread(check_alerts.enable, key)
    enqueue_maps(store, job, body, result_ids)
    store.update(job, "indexed", result_ids=result_ids)
    with store.connection:
        store.connection.execute(
            "INSERT OR IGNORE INTO check_alert_navigation(job_key,message_id,status) VALUES(?,?,'done')",
            (job["job_key"], result_ids[-1]))
    logger.info("Published check notice source=%s ids=%s", source.id, ids)


async def worker(reader, bot, directory):
    with single_instance(directory, "check-alerts.lock"):
        store = ServiceStore(directory / "check-alerts.sqlite3")
        store.recover()
        prepare_maps(store)
        prepare_navigation(store)
        try:
            await asyncio.to_thread(check_alerts.ensure_tables)
            source = await store.request(lambda: reader.get_entity("https://t.me/nazaicha"))
            if (not isinstance(source, types.Channel) or not source.broadcast
                    or source.id != SOURCE_ID or getattr(source, "noforwards", False)):
                raise ValueError("Check notice source identity or content permission changed")
            target = await store.request(lambda: bot.get_entity("https://t.me/haotianxp999888666"))
            if not isinstance(target, types.Channel) or not target.broadcast or target.id != TARGET_ID:
                raise ValueError("Check notice target identity changed")
            publisher = await store.request(bot.get_me)
            permissions = await store.request(lambda: bot.get_permissions(target, publisher))
            if not permissions.is_admin or not permissions.post_messages:
                raise ValueError("Publisher has no target-channel post permission")
            latest = await store.request(lambda: reader.get_messages(source, limit=1))
            store.initialize(source.id, latest[0].id if latest else 0)
            await restore_maps(store, source)
            while True:
                record_worker_heartbeat(store.connection, "check_alerts")
                try:
                    sent = store.connection.execute(
                        "SELECT * FROM jobs WHERE source=? AND target=? AND status='sent'",
                        (source.id, QUEUE)).fetchall()
                    for row in sent:
                        await asyncio.to_thread(check_alerts.enable, f"{source.id}:{row['job_key']}")
                        body = await asyncio.to_thread(check_alerts.indexed_body, f"{source.id}:{row['job_key']}")
                        enqueue_maps(store, row, body, json.loads(row["result_ids"] or "[]"))
                        store.update(row, "indexed", result_ids=json.loads(row["result_ids"] or "[]"))
                    await scan(reader, source, store, False)
                    queued = store.connection.execute(
                        "SELECT COUNT(*) FROM jobs WHERE source=? AND target=? AND status='queued'",
                        (source.id, QUEUE)).fetchone()[0]
                    if queued < 100:
                        await scan(reader, source, store, True)
                    job = store.pending(source.id, QUEUE)
                    if job:
                        try:
                            await publish(reader, bot, source, target, store, job)
                        except errors.FloodWaitError as error:
                            row = store.connection.execute(
                                "SELECT result_ids FROM jobs WHERE source=? AND target=? AND job_key=?",
                                (job["source"], job["target"], job["job_key"])).fetchone()
                            partial = json.loads(row["result_ids"] or "[]")
                            store.update(job, "uncertain" if partial else "queued", result_ids=partial or None,
                                         error="Flood wait after partial send" if partial else "Flood wait")
                            if partial:
                                mark_queued_map_first_uncertain(store, job)
                            raise
                        except (errors.RPCError, OSError, ValueError, pymysql.MySQLError) as error:
                            row = store.connection.execute(
                                "SELECT status,result_ids FROM jobs WHERE source=? AND target=? AND job_key=?",
                                (job["source"], job["target"], job["job_key"])).fetchone()
                            status = "uncertain" if row["status"] == "sending" else "failed"
                            if row["status"] != "sent":
                                store.update(job, status, result_ids=json.loads(row["result_ids"] or "[]") or None,
                                             error=str(error))
                                if status == "uncertain":
                                    mark_queued_map_first_uncertain(store, job)
                            raise
                    map_job = store.connection.execute(
                        "SELECT * FROM check_alert_maps WHERE status='queued' AND reply_id>?"
                        " ORDER BY rowid LIMIT 1", (MAP_FIRST_REPLY_ID,)).fetchone()
                    if map_job:
                        await publish_map(bot, target, store, map_job)
                    queue_navigation(store, source.id)
                    deadline = store.connection.execute(
                        "SELECT value FROM service_settings WHERE key='navigation_not_before'").fetchone()
                    if not deadline or deadline[0] <= time.time():
                        nav_job = store.connection.execute(
                            "SELECT * FROM check_alert_navigation WHERE status='queued' ORDER BY rowid LIMIT 1"
                        ).fetchone()
                        if nav_job:
                            await update_navigation(bot, target, store, nav_job)
                except errors.FloodWaitError as error:
                    record_worker_failure(store.connection, "check_alerts", error)
                    logger.warning("Check notice flood wait %s seconds; deadline retained", error.seconds)
                except (errors.RPCError, OSError, ValueError, pymysql.MySQLError) as error:
                    record_worker_failure(store.connection, "check_alerts", error)
                    logger.exception("Check notice worker failed; progress retained")
                    store.postpone(30)
                await asyncio.sleep(INTERVAL)
        finally:
            store.close()
