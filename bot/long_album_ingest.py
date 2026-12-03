"""Copy authorized long-video albums to the owned channel, with resumable progress."""
import argparse
import asyncio
from dataclasses import dataclass
import json
import logging
import math
import re
import sqlite3
import time
from types import SimpleNamespace
import unicodedata

from telethon import errors, types

from adult_ingest import AdultStore, create_reader
from channel_sync import complete_album, single_instance, state_directory
from channel_sync_clean import CONTACT_ENTITIES, LINK, MENTION

logger = logging.getLogger(__name__)
SOURCE_ID = 3800609123
SOURCE_USERNAME = "UUUUU8888899"
TARGET_ID = 3850586724
TARGET_USERNAME = "omgqTg"
SCAN_LIMIT = 50
MIN_DURATION = 20 * 60
TURN_INTERVAL = 10
FLOOD_EXTRA = 1
# ASCII boundaries recognize contacts immediately after Chinese caption text.
CAPTION_LINK = re.compile(rf"(?:{LINK.pattern})(?![\w-])", re.IGNORECASE | re.ASCII)
CAPTION_MENTION = re.compile(MENTION.pattern, re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class AlbumSource:
    source_id: int
    source_username: str
    target_id: int
    target_username: str
    state_file: str
    deduplicate: bool = True
    min_duration: int | None = MIN_DURATION
    include_single: bool = False
    live_only: bool = False
    reject_caption_contacts: bool = False


ORIGINAL_SOURCE = AlbumSource(SOURCE_ID, SOURCE_USERNAME, TARGET_ID, TARGET_USERNAME,
                              "long-album-ingest.sqlite3", deduplicate=False)
AV688_SOURCE = AlbumSource(1488881373, "AV688", 4345293784, "rhgqTg",
                           "long-album-ingest-1488881373.sqlite3", deduplicate=False)
VIDEOS_HD_SOURCE = AlbumSource(4312946859, "videosHD0", 4348598329, "gcsjht",
                               "long-album-ingest-4312946859.sqlite3",
                               deduplicate=False, include_single=True)
ORZMD_SOURCE = AlbumSource(2196058387, "orzmd", 4314063033, "gcceTg",
                           "long-album-ingest-2196058387.sqlite3", deduplicate=False)
MMB520A_SOURCE = AlbumSource(1741998364, "mmb520a", 4474230570, "jpmtTG",
                            "long-album-ingest-1741998364.sqlite3",
                            deduplicate=False, min_duration=None, include_single=True)
KOREAN_LIVE_SOURCE = AlbumSource(
    3737184371, "hgllju007nni2yy60u", 3838356684, "hgsjtg",
    "long-album-ingest-3737184371.sqlite3",
    deduplicate=False, include_single=True,
)
HUSRFH_SOURCE = AlbumSource(
    4398851169, "husrfh858ksahfhplsg", 4358728930, "dydsjdm",
    "long-album-ingest-4398851169.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
XIUWU_SOURCE = AlbumSource(
    3844298356, "xiuwu18t8o1ltyech", 4358728930, "dydsjdm",
    "long-album-ingest-3844298356.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
YHF_SOURCE = AlbumSource(
    4434651271, "yhf542ramwwblniz", 2658880747, "haotianyl299988866",
    "long-album-ingest-4434651271.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
OOPLKMM_SOURCE = AlbumSource(
    4333250715, "ooplkmm001aibxdygbgl", 4345293784, "rhgqTg",
    "long-album-ingest-4333250715.sqlite3",
    deduplicate=False, include_single=True, reject_caption_contacts=True,
)
TBHEJIE_SOURCE = AlbumSource(
    3820937006, "tbhejie6u9yrx62s", 4345293784, "rhgqTg",
    "long-album-ingest-3820937006.sqlite3",
    deduplicate=False, include_single=True, reject_caption_contacts=True,
)
MMK_SOURCE = AlbumSource(
    2137757879, "MMK66888", 4275947981, "gcthTg",
    "long-album-ingest-2137757879.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
JGFHD_SOURCE = AlbumSource(
    4456831801, "jgfhd27452bxlz16wpx", 2658880747, "haotianyl299988866",
    "long-album-ingest-4456831801.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
GFHFYY_SOURCE = AlbumSource(
    4295271531, "gfhfyy9r51somhed", 2658880747, "haotianyl299988866",
    "long-album-ingest-4295271531.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
MVSFHB_SOURCE = AlbumSource(
    4450756969, "mvsfhb4583t2cry3f875", 2658880747, "haotianyl299988866",
    "long-album-ingest-4450756969.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
YCC_SOURCE = AlbumSource(
    1809409949, "ycc778", 4474230570, "jpmtTG",
    "long-album-ingest-1809409949.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
ZHLOQ_SOURCE = AlbumSource(
    2318085688, "ZHLOQ", 4358728930, "dydsjdm",
    "long-album-ingest-2318085688.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
LSPFULIKU_SOURCE = AlbumSource(
    2153211695, "lspfuliku", 2658880747, "haotianyl299988866",
    "long-album-ingest-2153211695.sqlite3",
    deduplicate=False, min_duration=None, include_single=True,
    reject_caption_contacts=True,
)
SOURCES = (ORIGINAL_SOURCE, AV688_SOURCE, VIDEOS_HD_SOURCE, ORZMD_SOURCE, MMB520A_SOURCE,
           KOREAN_LIVE_SOURCE, HUSRFH_SOURCE, XIUWU_SOURCE, YHF_SOURCE,
           OOPLKMM_SOURCE, TBHEJIE_SOURCE, MMK_SOURCE,
           JGFHD_SOURCE, GFHFYY_SOURCE, MVSFHB_SOURCE, YCC_SOURCE, ZHLOQ_SOURCE,
           LSPFULIKU_SOURCE)


class SourceValidationError(ValueError):
    pass


class SharedRateLimiter:
    def __init__(self, path, deadlines=()):
        self.connection = sqlite3.connect(path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS policy (id INTEGER PRIMARY KEY CHECK(id=1), not_before REAL NOT NULL)")
        with self.connection:
            self.connection.execute("INSERT OR IGNORE INTO policy VALUES(1,0)")
            for deadline in deadlines:
                self.connection.execute("UPDATE policy SET not_before=MAX(not_before,?) WHERE id=1",
                                        (deadline,))
        self.lock = asyncio.Lock()
        self.turn_lock = asyncio.Lock()

    def deadline(self):
        return self.connection.execute("SELECT not_before FROM policy WHERE id=1").fetchone()[0]

    def postpone(self, seconds):
        with self.connection:
            self.connection.execute("UPDATE policy SET not_before=MAX(not_before,?) WHERE id=1",
                                    (time.time() + seconds,))

    async def request(self, operation):
        async with self.lock:
            while self.deadline() > time.time():
                await asyncio.sleep(min(30, self.deadline() - time.time()))
            try:
                return await operation()
            except errors.FloodWaitError as error:
                self.postpone(error.seconds + FLOOD_EXTRA)
                raise

    async def run_turn(self, operation):
        async with self.turn_lock:
            while self.deadline() > time.time():
                await asyncio.sleep(min(30, self.deadline() - time.time()))
            try:
                return await operation()
            finally:
                self.postpone(TURN_INTERVAL)

    def close(self):
        self.connection.close()


class AlbumStore(AdultStore):
    def __init__(self, path, *, recover=False, config=ORIGINAL_SOURCE, limiter=None):
        super().__init__(path)
        self.config = config
        self.limiter = limiter
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS album_progress (
                id INTEGER PRIMARY KEY CHECK(id=1),
                boundary INTEGER NOT NULL, history INTEGER NOT NULL DEFAULT 0,
                live INTEGER NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
                target_cursor INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS album_jobs (
                group_id INTEGER PRIMARY KEY, message_ids TEXT NOT NULL,
                historical INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                result_ids TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS album_owned (
                document_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL
            );
        """)
        if recover:
            with self.connection:
                interrupted = self.connection.execute(
                    "UPDATE album_jobs SET status='uncertain',"
                    " error='Interrupted during publication; inspect target before retrying'"
                    " WHERE status='sending'").rowcount
                if interrupted or self.connection.execute(
                    "SELECT 1 FROM album_jobs WHERE status='uncertain' LIMIT 1"
                ).fetchone():
                    self.connection.execute(
                        "INSERT INTO service_settings VALUES('enabled',0)"
                        " ON CONFLICT(key) DO UPDATE SET value=0")

    async def request(self, operation):
        if self.limiter:
            return await self.limiter.request(operation)
        while self.deadline() > time.time():
            await asyncio.sleep(min(30, self.deadline() - time.time()))
        try:
            return await operation()
        except errors.FloodWaitError as error:
            self.postpone(error.seconds + FLOOD_EXTRA)
            raise

    def postpone(self, seconds):
        if self.limiter:
            self.limiter.postpone(seconds)
        else:
            super().postpone(seconds)

    def initialize(self, boundary):
        with self.connection:
            inserted = self.connection.execute(
                "INSERT OR IGNORE INTO album_progress(id,boundary,history,live,complete) VALUES(1,?,?,?,?)",
                (boundary, boundary if self.config.live_only else 0,
                 boundary, int(self.config.live_only))).rowcount
            if inserted and self.config.live_only:
                self.connection.execute(
                    "INSERT INTO service_settings VALUES('activation_at',?)",
                    (math.ceil(time.time()),))

    def progress_row(self):
        return self.connection.execute("SELECT * FROM album_progress WHERE id=1").fetchone()

    def pending_album(self):
        return self.connection.execute(
            "SELECT * FROM album_jobs WHERE status='queued' ORDER BY historical,rowid LIMIT 1"
        ).fetchone()

    def confirm_empty_target(self):
        with self.connection:
            self.connection.execute(
                "INSERT INTO service_settings VALUES('empty_target_confirmed',1)"
                " ON CONFLICT(key) DO UPDATE SET value=1")

    def empty_target_confirmed(self):
        row = self.connection.execute(
            "SELECT value FROM service_settings WHERE key='empty_target_confirmed'").fetchone()
        return bool(row and row[0] == 1)

    def update_album(self, job, status, error=None, result_ids=None):
        with self.connection:
            self.connection.execute(
                "UPDATE album_jobs SET status=?,error=?,result_ids=? WHERE group_id=?",
                (status, error, json.dumps(result_ids) if result_ids is not None else None,
                 job["group_id"]))


def video_documents(messages):
    return [
        (message.document, attribute)
        for message in messages if getattr(message, "document", None)
        for attribute in message.document.attributes
        if isinstance(attribute, types.DocumentAttributeVideo)
        and not getattr(attribute, "round_message", False)
    ]


def is_candidate(messages, config):
    if config.min_duration is None:
        return (any(isinstance(message.media, types.MessageMediaPhoto) for message in messages)
                or bool(video_documents(messages)))
    return any(attribute.duration is None or attribute.duration > config.min_duration
               for _, attribute in video_documents(messages))


def has_caption_contacts(messages):
    for message in messages:
        if any(type(entity).__name__ in CONTACT_ENTITIES
               for entity in getattr(message, "entities", None) or ()):
            return True
        text = unicodedata.normalize("NFKC", message.message or "")
        text = "".join(char for char in text if unicodedata.category(char) != "Cf")
        if CAPTION_LINK.search(text) or CAPTION_MENTION.search(text):
            return True
    return False


async def scan_target(client, target, store):
    if not store.config.deduplicate:
        return True
    cursor = store.progress_row()["target_cursor"]

    async def fetch():
        return [message async for message in client.iter_messages(
            target, min_id=cursor, reverse=True, limit=SCAN_LIMIT)]

    messages = await store.request(fetch)
    if not cursor and not messages and not store.empty_target_confirmed():
        raise ValueError("Target history is empty or inaccessible; duplicate inventory cannot be verified")
    with store.connection:
        for message in messages:
            for document, _ in video_documents([message]):
                store.connection.execute(
                    "INSERT OR IGNORE INTO album_owned VALUES (?,?)", (document.id, message.id))
            store.connection.execute(
                "UPDATE album_progress SET target_cursor=MAX(target_cursor,?) WHERE id=1",
                (message.id,))
    return len(messages) < SCAN_LIMIT


async def scan_source(client, source, store, *, historical):
    state = store.progress_row()
    if historical and (store.config.live_only or state["complete"]):
        return
    activation = store.activation() if store.config.live_only else None
    if store.config.live_only and activation is None:
        raise ValueError("Live-only source activation is missing")
    column = "history" if historical else "live"
    options = {"min_id": state[column], "reverse": True, "limit": SCAN_LIMIT}
    if historical:
        options["max_id"] = state["boundary"] + 1

    async def fetch():
        return [message async for message in client.iter_messages(source, **options)]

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
        if time.time() - max(message.date.timestamp() for message in group) < 30:
            return
        if group[0].grouped_id or store.config.include_single:
            same_group = ([message for message in messages
                           if message.grouped_id == group[0].grouped_id]
                          if group[0].grouped_id else group)
            candidate = is_candidate(same_group, store.config)
            # Reuse the batch only when complete_album's entire ID window is present.
            fully_in_batch = (not group[0].grouped_id or (
                min(message.id for message in same_group) - 9 >= messages[0].id
                and max(message.id for message in same_group) + 9 <= messages[-1].id))
            if candidate or not fully_in_batch:
                complete = (same_group if fully_in_batch else
                            await store.request(lambda: complete_album(client, source, group)))
                if len(complete) > 10:
                    raise ValueError("Source album exceeds Telegram's ten-item limit")
                if time.time() - max(message.date.timestamp() for message in complete) < 30:
                    return
                ids = [message.id for message in complete]
                eligible_time = not store.config.live_only or all(
                    message.id > state["boundary"] and message.date.timestamp() >= activation
                    for message in complete)
                if eligible_time and is_candidate(complete, store.config):
                    blocked = store.config.reject_caption_contacts and has_caption_contacts(complete)
                    with store.connection:
                        inserted = store.connection.execute(
                            "INSERT OR IGNORE INTO album_jobs"
                            "(group_id,message_ids,historical,status,error) VALUES(?,?,?,?,?)",
                            (group[0].grouped_id or -group[0].id, json.dumps(ids), int(historical),
                             "skipped" if blocked else "queued",
                             "Caption contains a URL or Telegram contact" if blocked else None)).rowcount
                    if inserted and blocked:
                        logger.info("Skipped caption contact: source=%s source_ids=%s",
                                    store.config.source_username, ids)
        # History-enabled sources queue boundary-spanning groups once; each cursor
        # advances only over messages belonging to its own scan.
        with store.connection:
            store.connection.execute(
                f"UPDATE album_progress SET {column}=MAX({column},?) WHERE id=1",
                (group[-1].id,))
    if historical and len(messages) < SCAN_LIMIT:
        with store.connection:
            store.connection.execute("UPDATE album_progress SET complete=1 WHERE id=1")


async def publish_album(client, source, target, store, job):
    if source.id != store.config.source_id:
        raise SourceValidationError("Source identity changed")
    ids = json.loads(job["message_ids"])
    if (not isinstance(ids, list) or not ids or len(ids) > 10
            or any(type(ident) is not int or ident < 1 for ident in ids)
            or ids != sorted(set(ids))):
        raise ValueError("Stored source album IDs are invalid")
    if job["group_id"] < 0:
        if not store.config.include_single or ids != [-job["group_id"]]:
            raise ValueError("Stored single-media IDs are invalid")
        complete = await store.request(lambda: client.get_messages(source, ids=ids))
        if any(message is None or message.grouped_id for message in complete):
            raise ValueError("Source single media changed or is unavailable")
    else:
        members = [SimpleNamespace(id=ident, grouped_id=job["group_id"]) for ident in ids]
        complete = await store.request(lambda: complete_album(client, source, members))
    if [message.id for message in complete] != ids:
        raise ValueError("Source album changed; inspect before publication")
    if store.config.live_only:
        state = store.progress_row()
        activation = store.activation()
        if (job["historical"] or activation is None
                or any(message.id <= state["boundary"] or message.date.timestamp() < activation
                       for message in complete)):
            raise ValueError("Source media precedes live-only collection activation")
    if store.config.reject_caption_contacts and has_caption_contacts(complete):
        store.update_album(job, "skipped", "Caption contains a URL or Telegram contact")
        logger.info("Skipped caption contact before publication: source=%s source_ids=%s",
                    store.config.source_username, ids)
        return
    videos = video_documents(complete)
    durations = [attribute.duration for _, attribute in videos]
    if store.config.min_duration is not None and not any(
        duration is not None and duration > store.config.min_duration for duration in durations
    ):
        if any(duration is None for duration in durations):
            raise ValueError("Video duration unavailable; cannot determine eligibility")
        store.update_album(job, "skipped", "No video strictly longer than 20 minutes")
        return
    if (len(complete) < 2 and job["group_id"] > 0) or any(
        not (isinstance(message.media, types.MessageMediaPhoto)
             or (isinstance(message.media, types.MessageMediaDocument)
                 and any(isinstance(attribute, types.DocumentAttributeVideo)
                         for attribute in message.document.attributes)))
        for message in complete
    ):
        raise ValueError("Unsupported or incomplete album; not publishing part of it")
    if store.config.deduplicate:
        for document, _ in videos:
            if store.connection.execute(
                "SELECT 1 FROM album_owned WHERE document_id=?", (document.id,)
            ).fetchone():
                store.update_album(job, "duplicate",
                                   "At least one album video already exists in target; entire album skipped")
                return
    if not store.enabled():
        return
    paused = object()

    async def send():
        if not store.enabled():
            return paused
        store.update_album(job, "sending")
        return await client.forward_messages(
            target, ids, from_peer=source, drop_author=True,
            drop_media_captions=False, silent=True)

    try:
        sent = await store.request(send)
    except errors.ChatForwardsRestrictedError:
        store.update_album(job, "failed", "Telegram rejected forwarding from protected source")
        store.set_enabled(False)
        raise
    except errors.FloodWaitError:
        store.update_album(job, "queued", "Telegram rate limit; waiting before retry")
        raise
    if sent is paused:
        return
    if (not isinstance(sent, (list, tuple)) or len(sent) != len(complete)
            or any(not getattr(message, "id", None) for message in sent)):
        raise RuntimeError("Publication outcome unknown")
    with store.connection:
        store.connection.execute(
            "UPDATE album_jobs SET status='sent',error=NULL,result_ids=? WHERE group_id=?",
            (json.dumps([message.id for message in sent]), job["group_id"]))
        for source_message, target_message in zip(complete, sent):
            for document, _ in video_documents([source_message]):
                store.connection.execute(
                    "INSERT OR IGNORE INTO album_owned VALUES (?,?)", (document.id, target_message.id))
    logger.info("Published album source=%s source_ids=%s target_ids=%s",
                store.config.source_username, ids, [message.id for message in sent])


async def source_worker(directory, config, limiter):
    store = AlbumStore(directory / config.state_file, recover=True, config=config, limiter=limiter)
    client = None
    source = target = None

    async def process_turn():
        nonlocal client, source, target
        if not store.enabled():
            return
        if client is None:
            client = create_reader(directory)
        if not client.is_connected():
            logger.info("Long-album connecting source=%s", config.source_username)
            await store.request(client.connect)
            source = target = None
        if source is None:
            me = await store.request(client.get_me)
            if not me or me.bot:
                raise ValueError("Publication requires an authorized user account")
            logger.info("Long-album account verified source=%s", config.source_username)
            resolved_source = await store.request(
                lambda: client.get_entity(f"https://t.me/{config.source_username}"))
            resolved_target = await store.request(
                lambda: client.get_entity(f"https://t.me/{config.target_username}"))
            if (not isinstance(resolved_source, types.Channel) or not resolved_source.broadcast
                    or resolved_source.id != config.source_id
                    or (resolved_source.username or "").casefold() != config.source_username.casefold()):
                raise ValueError("Source identity changed")
            if (not isinstance(resolved_target, types.Channel) or not resolved_target.broadcast
                    or resolved_target.id != config.target_id
                    or (resolved_target.username or "").casefold() != config.target_username.casefold()):
                raise ValueError("Target identity changed")
            permissions = await store.request(lambda: client.get_permissions(resolved_target, me))
            if not permissions.is_admin or not permissions.post_messages:
                raise ValueError("Target posting permission is missing")
            if store.progress_row() is None:
                latest = await store.request(lambda: client.get_messages(resolved_source, limit=1))
                store.initialize(latest[0].id if latest else 0)
            source, target = resolved_source, resolved_target
            logger.info("Long-album collector ready: @%s -> @%s",
                        config.source_username, config.target_username)
        if not await scan_target(client, target, store):
            return
        if not store.pending_album():
            await scan_source(client, source, store, historical=False)
            if not store.pending_album():
                await scan_source(client, source, store, historical=True)
        job = store.pending_album()
        if job:
            logger.info("Long-album processing source=%s group=%s",
                        config.source_username, job["group_id"])
            try:
                await publish_album(client, source, target, store, job)
            except errors.FloodWaitError:
                raise
            except (OSError, ConnectionError, TimeoutError, errors.RPCError,
                    ValueError, RuntimeError) as error:
                current = store.connection.execute(
                    "SELECT status FROM album_jobs WHERE group_id=?", (job["group_id"],)
                ).fetchone()["status"]
                store.update_album(job, "uncertain" if current == "sending" else "failed",
                                   f"{type(error).__name__}: {error}")
                logger.exception("Album job requires inspection: source=%s group=%s",
                                 config.source_username, job["group_id"])
                if current == "sending" or isinstance(error, SourceValidationError) or (
                    isinstance(error, errors.RPCError) and error.code in (400, 401, 403, 406)
                ):
                    store.set_enabled(False)

    try:
        while True:
            if not store.enabled():
                if client and client.is_connected():
                    await client.disconnect()
                source = target = None
                await asyncio.sleep(10)
                continue
            try:
                await limiter.run_turn(process_turn)
            except errors.FloodWaitError as error:
                logger.warning("Long-album rate limit: %s seconds; waiting", error.seconds)
            except (ValueError, errors.RPCError) as error:
                logger.exception("Long-album collector paused source=%s: %s", config.source_username, error)
                store.set_enabled(False)
                source = target = None
            except (OSError, ConnectionError, TimeoutError) as error:
                logger.exception("Long-album connection failure source=%s: %s", config.source_username, error)
                if client and client.is_connected():
                    await client.disconnect()
                source = target = None
                store.postpone(60)
            await asyncio.sleep(TURN_INTERVAL)
    finally:
        try:
            if client:
                await client.disconnect()
        finally:
            store.close()


async def worker(directory):
    with single_instance(directory, "long-album-ingest.lock"):
        deadlines = []
        for config in SOURCES:
            store = AlbumStore(directory / config.state_file, config=config)
            try:
                deadlines.append(store.deadline())
            finally:
                store.close()
        limiter = SharedRateLimiter(directory / "long-album-rate.sqlite3", deadlines)
        try:
            async with asyncio.TaskGroup() as tasks:
                for config in SOURCES:
                    tasks.create_task(source_worker(directory, config, limiter))
        finally:
            limiter.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "disable", "status", "run", "confirm-empty-target"))
    parser.add_argument("--source", choices=[config.source_username for config in SOURCES])
    args = parser.parse_args()
    directory = state_directory()
    directory.mkdir(parents=True, exist_ok=True)
    if args.action == "run":
        if args.source:
            parser.error("run starts all sources; --source is only for per-source management")
        logging.basicConfig(
            filename=directory / "long-album-ingest.log",
            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        logging.getLogger("telethon").setLevel(logging.WARNING)
        asyncio.run(worker(directory))
        return
    selected = args.source or SOURCE_USERNAME
    config = next(config for config in SOURCES if config.source_username == selected)
    store = AlbumStore(directory / config.state_file, config=config)
    try:
        if args.action == "confirm-empty-target":
            store.confirm_empty_target()
        elif args.action != "status":
            if args.action == "enable" and store.connection.execute(
                "SELECT 1 FROM album_jobs WHERE status IN ('sending','uncertain') LIMIT 1"
            ).fetchone():
                raise ValueError("Publication outcome needs inspection before enabling")
            store.set_enabled(args.action == "enable")
        print(f"source={config.source_username} target={config.target_username} enabled={store.enabled()}")
        rate_file = directory / "long-album-rate.sqlite3"
        if rate_file.exists():
            with sqlite3.connect(rate_file.as_uri() + "?mode=ro", uri=True) as db:
                shared_deadline = db.execute("SELECT not_before FROM policy WHERE id=1").fetchone()[0]
            print(f"not_before={max(store.deadline(), shared_deadline)}")
        else:
            print(f"not_before={store.deadline()}")
        state = store.progress_row()
        if state:
            print(f"boundary={state['boundary']} history={state['history']} live={state['live']} "
                  f"history_complete={state['complete']} target_cursor={state['target_cursor']}")
        for row in store.connection.execute(
            "SELECT status,COUNT(*) AS total FROM album_jobs GROUP BY status ORDER BY status"
        ):
            print(f"{row['status']}: {row['total']}")
    finally:
        store.close()


if __name__ == "__main__":
    main()
