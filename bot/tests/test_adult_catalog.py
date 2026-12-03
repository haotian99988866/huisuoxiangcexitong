import asyncio
import io
import tempfile
import unittest
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
import pymysql
from telethon import errors, types

import adult_catalog
import adult_ingest
import api_server


class AdultCatalogTests(unittest.TestCase):
    def test_pagination_and_source_link(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"n": 25}
        cur.fetchall.return_value = [{"source_id": adult_catalog.CHANNEL_ID, "message_id": 12,
                                      "title": "测试", "duration": 12, "has_cover": True}]
        with patch.object(adult_catalog, "get_conn", return_value=conn):
            result = adult_catalog.catalog("测试", 1)
        self.assertEqual(result["items"][0]["url"], "https://t.me/rhgqTg/12")
        self.assertEqual(result["items"][0]["cover"], f"adult-cover/{adult_catalog.CHANNEL_ID}/12")
        self.assertEqual(result["items"][0]["id"], f"{adult_catalog.CHANNEL_ID}:12")
        self.assertEqual(len(result["categories"]), 8)
        self.assertTrue(result["has_more"])
        self.assertEqual(cur.execute.call_args.args[1][-2:], [24, 0])

    def test_invalid_page_does_not_query_database(self):
        with patch.object(adult_catalog, "get_conn") as connect:
            for value in (0, True, "2", 10001):
                with self.assertRaises(ValueError):
                    adult_catalog.catalog(page=value)
            connect.assert_not_called()

    def test_category_filters_by_source_and_rejects_unknown_source(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"n": 0}
        cur.fetchall.return_value = []
        with patch.object(adult_catalog, "get_conn", return_value=conn) as connect:
            result = adult_catalog.catalog("测试", category="3850586724")
            self.assertEqual(result["items"], [])
            sql, args = cur.execute.call_args.args
            self.assertIn("source_id=%s", sql)
            self.assertEqual(args, ["%测试%", 3850586724, 24, 0])
            connect.reset_mock()
            with self.assertRaises(ValueError):
                adult_catalog.catalog(category="999")
            with self.assertRaises(ValueError):
                adult_catalog.catalog(category="4474230570")
            connect.assert_not_called()

    def test_removed_model_source_is_excluded_from_all_and_cover(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"n": 0}
        cur.fetchall.return_value = []
        with patch.object(adult_catalog, "get_conn", return_value=conn):
            result = adult_catalog.catalog()
        self.assertNotIn("4474230570", {item["id"] for item in result["categories"]})
        self.assertIn("source_id<>4474230570", cur.execute.call_args.args[0])
        with self.assertRaises(ValueError):
            adult_catalog.has_cover(12, 4474230570)

    def test_same_message_id_in_different_sources_has_distinct_links(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"n": 2}
        cur.fetchall.return_value = [
            {"source_id": source, "message_id": 12, "title": "测试", "duration": None, "has_cover": True}
            for source in (4345293784, 3850586724)
        ]
        with patch.object(adult_catalog, "get_conn", return_value=conn):
            items = adult_catalog.catalog()["items"]
        self.assertNotEqual(items[0]["id"], items[1]["id"])
        self.assertNotEqual(items[0]["url"], items[1]["url"])
        self.assertNotEqual(items[0]["cover"], items[1]["cover"])

    def test_cover_is_decoded_and_written_atomically(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "12.jpg"
            original = io.BytesIO()
            Image.new("RGB", (800, 400), "white").save(original, "JPEG")
            with patch.object(adult_catalog, "cover_path", return_value=path):
                adult_ingest.save_cover(original.getvalue(), adult_catalog.CHANNEL_ID, 12)
            with Image.open(path) as image:
                self.assertEqual(image.size, (640, 320))
            self.assertFalse(path.with_suffix(".part").exists())

    def test_cover_path_uses_existing_service_media_directory(self):
        path = adult_catalog.cover_path(12)
        self.assertEqual((path.parent.name, path.name), ("adult", "12.jpg"))
        with self.assertRaises(ValueError):
            adult_catalog.cover_path(-1)
        other = adult_catalog.cover_path(12, 3850586724)
        self.assertNotEqual(path, other)
        self.assertEqual(other.name, "3850586724-12.jpg")

    def test_title_comes_from_album_caption_and_removes_links(self):
        messages = [SimpleNamespace(message="测试片名 https://t.me/example\n其他说明"),
                    SimpleNamespace(message=None)]
        self.assertEqual(adult_ingest.title_for(messages, 10), "测试片名")
        self.assertEqual(adult_ingest.title_for([SimpleNamespace(message="")], 10), "影片 10")


class AdultCatalogApiTests(unittest.TestCase):
    def setUp(self):
        self.client = api_server.app.test_client()

    def test_catalog_response_and_errors(self):
        with patch.object(adult_catalog, "catalog", return_value={"items": [], "has_more": False}) as catalog:
            response = self.client.post("/webhook", json={"action": "get_adult_videos", "page": 2})
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            catalog.assert_called_once_with(None, 2, category=None)
        with patch.object(adult_catalog, "catalog", side_effect=ValueError("页码错误")):
            self.assertEqual(self.client.post("/webhook", json={"action": "get_adult_videos"}).status_code, 400)
        with patch.object(adult_catalog, "catalog", side_effect=api_server.pymysql.OperationalError("offline")):
            self.assertEqual(self.client.post("/webhook", json={"action": "get_adult_videos"}).status_code, 503)

    def test_tenant_cannot_access_catalog_or_cover(self):
        with patch.object(api_server, "load_tenant", return_value={"venue_ids": [1]}), \
                patch.object(adult_catalog, "catalog") as catalog, \
                patch.object(adult_catalog, "has_cover") as cover:
            self.assertEqual(self.client.post("/webhook", headers={"X-Tenant": "shop"},
                                             json={"action": "get_adult_videos"}).status_code, 403)
            self.assertEqual(self.client.get("/adult-cover/12?tenant=shop").status_code, 403)
            catalog.assert_not_called()
            cover.assert_not_called()


class AdultCatalogDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = adult_catalog.get_conn()
        cls.database = "test_adult_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(host=cls.root.host, port=cls.root.port, user=cls.root.user,
                                   password=cls.root.password, database=cls.database, charset="utf8mb4",
                                   cursorclass=pymysql.cursors.DictCursor)

        cls.connect = staticmethod(connect)
        patcher = patch("adult_catalog.get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def test_existing_catalog_is_preserved_and_source_ids_do_not_collide(self):
        adult_catalog.ensure_tables()
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO adult_video_catalog VALUES (12,'旧记录',60,1,'2026-11-01 00:00:00')")
            conn.commit()
        finally:
            conn.close()
        adult_catalog.ensure_tables()
        adult_catalog.ensure_tables()
        adult_catalog.save(3850586724, 12, "新记录", 120, True, datetime(2026, 12, 1))

        all_items = adult_catalog.catalog()["items"]
        self.assertEqual(len(all_items), 2)
        self.assertEqual({item["id"] for item in all_items}, {"4345293784:12", "3850586724:12"})
        self.assertEqual(adult_catalog.catalog(category="4345293784")["items"][0]["title"], "旧记录")
        self.assertTrue(adult_catalog.has_cover(12, 4345293784))
        self.assertTrue(adult_catalog.has_cover(12, 3850586724))


class AdultIngestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = adult_ingest.AdultStore(Path(folder.name) / "jobs.sqlite3")
        self.addCleanup(self.store.close)
        self.store.set_enabled(True)
        self.store.initialize(adult_catalog.CHANNEL_ID, 20)
        self.channel = SimpleNamespace(id=adult_catalog.CHANNEL_ID, noforwards=False)
        self.date = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.store.activation = lambda: self.date.timestamp() - 1

        async def request(operation):
            return await operation()
        self.store.request = request

    def message(self, ident, group=None, text="", photo=None, video=None):
        return SimpleNamespace(id=ident, grouped_id=group, message=text, date=self.date,
                               photo=photo, video=video, noforwards=False)

    async def test_scan_skips_pre_activation_and_enqueues_new_messages(self):
        old = self.message(21)
        old.date = self.date - timedelta(seconds=2)
        new = self.message(22, video=SimpleNamespace(attributes=[]))

        async def iterator(channel, **options):
            self.assertEqual(options, {"limit": 50, "min_id": 20, "reverse": True})
            for item in (old, new):
                yield item

        await adult_ingest.scan(SimpleNamespace(iter_messages=iterator), self.channel, self.store)
        jobs = self.store.connection.execute("SELECT message_ids FROM jobs").fetchall()
        self.assertEqual([row["message_ids"] for row in jobs], ["[22]"])
        self.assertEqual(self.store.cursor(self.channel.id)["live"], 22)

    async def test_flood_wait_persists_extra_safety_margin(self):
        store = adult_ingest.AdultStore(":memory:")
        self.addCleanup(store.close)
        operation = AsyncMock(side_effect=errors.FloodWaitError(None, capture=25))
        with patch.object(store, "deadline", return_value=0), patch.object(store, "postpone") as postpone:
            with self.assertRaises(errors.FloodWaitError):
                await store.request(operation)
        postpone.assert_called_once_with(85)

    async def test_normal_requests_do_not_add_per_request_cooldown(self):
        store = adult_ingest.AdultStore(":memory:")
        self.addCleanup(store.close)
        with patch.object(store, "deadline", return_value=0), patch.object(store, "postpone") as postpone:
            await store.request(AsyncMock())
            await store.request(AsyncMock())
        postpone.assert_not_called()

    async def test_saved_cooldown_is_still_observed_after_restart(self):
        self.store.connection.execute(
            "INSERT INTO service_settings VALUES('not_before',100)")
        self.store.connection.commit()
        operation = AsyncMock()
        with patch.object(adult_ingest.time, "time", return_value=90) as clock:
            async def sleep(delay):
                operation.assert_not_awaited()
                self.assertEqual(delay, 10)
                clock.return_value = 100

            with patch.object(adult_ingest.asyncio, "sleep", side_effect=sleep):
                await self.store.request(operation)
        operation.assert_awaited_once()
        self.assertEqual(self.store.deadline(), 100)

    async def test_queued_job_is_processed_without_rescanning_source(self):
        self.store.enqueue(self.channel.id, adult_ingest.DESTINATION, [21])
        with patch.object(adult_ingest, "scan", AsyncMock()) as scan, \
                patch.object(adult_ingest, "collect", AsyncMock()) as collect:
            await adult_ingest.process_source(None, self.channel, self.store)
        scan.assert_not_awaited()
        self.assertEqual(collect.await_args.args[3]["message_ids"], "[21]")

    async def test_empty_queue_scans_then_processes_discovered_job(self):
        async def scan(reader, channel, store):
            store.enqueue(channel.id, adult_ingest.DESTINATION, [21])

        with patch.object(adult_ingest, "scan", AsyncMock(side_effect=scan)) as scan_call, \
                patch.object(adult_ingest, "collect", AsyncMock()) as collect:
            await adult_ingest.process_source(None, self.channel, self.store)
        scan_call.assert_awaited_once()
        collect.assert_awaited_once()

    async def test_disabling_during_scan_does_not_start_collection(self):
        async def scan(reader, channel, store):
            store.enqueue(channel.id, adult_ingest.DESTINATION, [21])
            store.set_enabled(False)

        with patch.object(adult_ingest, "scan", AsyncMock(side_effect=scan)), \
                patch.object(adult_ingest, "collect", AsyncMock()) as collect:
            await adult_ingest.process_source(None, self.channel, self.store)
        collect.assert_not_awaited()

    async def test_scan_advances_past_non_video_without_creating_jobs(self):
        async def iterator(channel, **options):
            yield self.message(21, photo=SimpleNamespace())
            yield self.message(22)

        await adult_ingest.scan(SimpleNamespace(iter_messages=iterator), self.channel, self.store)
        self.assertEqual(self.store.cursor(self.channel.id)["live"], 22)
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    async def test_worker_rotates_one_source_per_three_second_turn(self):
        store = adult_ingest.AdultStore(":memory:")
        self.addCleanup(store.close)
        store.set_enabled(True)
        source_ids = list(adult_catalog.CATALOG_SOURCES)
        for source_id in source_ids:
            store.initialize(source_id, 20)
        store.activate()
        channels = {}
        for source_id, (_, username) in adult_catalog.CATALOG_SOURCES.items():
            channel = MagicMock(spec=types.Channel)
            channel.id, channel.username = source_id, username
            channel.broadcast, channel.noforwards = True, False
            channels[username] = channel

        async def request(operation):
            return await operation()

        store.request = request
        reader = SimpleNamespace(
            is_connected=MagicMock(return_value=True),
            is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(bot=False)),
            get_entity=AsyncMock(side_effect=lambda username: channels[username]),
            disconnect=AsyncMock(),
        )
        delays = []

        async def sleep(delay):
            delays.append(delay)
            if len(delays) == 3:
                raise asyncio.CancelledError

        with patch.object(adult_ingest, "single_instance", return_value=nullcontext()), \
                patch.object(adult_ingest, "AdultStore", return_value=store), \
                patch.object(adult_ingest, "create_reader", return_value=reader), \
                patch.object(adult_catalog, "ensure_tables"), \
                patch.object(adult_ingest, "process_source", AsyncMock()) as process, \
                patch.object(adult_ingest.asyncio, "sleep", side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                await adult_ingest.worker(Path("."))
        self.assertEqual([call.args[1].id for call in process.await_args_list], source_ids[:3])
        self.assertEqual(delays, [3, 3, 3])

    async def test_activation_requires_all_sources_and_persists_cutoff(self):
        store = adult_ingest.AdultStore(":memory:")
        self.addCleanup(store.close)
        store.initialize(adult_catalog.CHANNEL_ID, 20)
        with self.assertRaises(ValueError):
            store.activate()
        for source in adult_catalog.SOURCES:
            store.initialize(source, 20)
        with patch("adult_ingest.time.time", return_value=100.25):
            store.activate()
        self.assertEqual(store.activation(), 101)
        with patch("adult_ingest.time.time", return_value=200):
            store.activate()
        self.assertEqual(store.activation(), 101)

    async def test_collection_switch_defaults_off_and_persists(self):
        store = adult_ingest.AdultStore(":memory:")
        self.addCleanup(store.close)
        self.assertFalse(store.enabled())
        store.set_enabled(True)
        self.assertTrue(store.enabled())
        store.set_enabled(False)
        self.assertFalse(store.enabled())

    async def test_protected_source_pauses_instead_of_repeated_requests(self):
        channel = MagicMock(spec=types.Channel)
        channel.id = adult_catalog.CHANNEL_ID
        channel.username = adult_catalog.CHANNEL_USERNAME
        channel.broadcast = True
        channel.noforwards = True
        reader = SimpleNamespace(
            is_connected=MagicMock(return_value=True),
            is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(bot=False)),
            get_entity=AsyncMock(return_value=channel),
            disconnect=AsyncMock(),
        )
        store = MagicMock()
        store.enabled.return_value = True

        async def request(operation):
            return await operation()

        store.request = request
        with patch.object(adult_ingest, "single_instance", return_value=nullcontext()), \
                patch.object(adult_ingest, "AdultStore", return_value=store), \
                patch.object(adult_ingest, "create_reader", return_value=reader), \
                patch.object(adult_catalog, "ensure_tables"), \
                patch.object(adult_ingest.asyncio, "sleep", side_effect=asyncio.CancelledError), \
                self.assertLogs("adult_ingest"):
            with self.assertRaises(asyncio.CancelledError):
                await adult_ingest.worker(Path("."))
        store.set_enabled.assert_called_once_with(False)
        reader.get_entity.assert_awaited_once()

    async def test_album_crossing_initial_boundary_is_not_queued(self):
        photo = self.message(19, 99, "测试片名")
        middle = self.message(20, 99)
        video = self.message(21, 99, video=SimpleNamespace(attributes=[]))

        async def iterator(channel, **options):
            yield video

        reader = SimpleNamespace(iter_messages=iterator)
        with patch.object(adult_ingest, "complete_album", AsyncMock(return_value=[photo, middle, video])):
            await adult_ingest.scan(reader, self.channel, self.store)
        rows = self.store.connection.execute("SELECT message_ids FROM jobs").fetchall()
        self.assertEqual(rows, [])
        self.assertEqual(self.store.cursor(self.channel.id)["live"], 21)

    async def test_album_crossing_activation_time_is_not_queued(self):
        photo = self.message(21, 99)
        photo.date = self.date - timedelta(seconds=2)
        video = self.message(22, 99, video=SimpleNamespace(attributes=[]))

        async def iterator(channel, **options):
            yield video

        with patch.object(adult_ingest, "complete_album", AsyncMock(return_value=[photo, video])):
            await adult_ingest.scan(SimpleNamespace(iter_messages=iterator), self.channel, self.store)
        self.assertEqual(self.store.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
        self.assertEqual(self.store.cursor(self.channel.id)["live"], 22)

    async def test_collection_rejects_old_job_even_if_it_was_queued(self):
        old = self.message(21, video=SimpleNamespace(attributes=[]))
        old.date = self.date - timedelta(seconds=2)
        self.store.enqueue(self.channel.id, adult_ingest.DESTINATION, [21])
        job = self.store.pending(self.channel.id, adult_ingest.DESTINATION)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=self.channel),
                                 get_messages=AsyncMock(return_value=[old]))
        with patch.object(adult_catalog, "save") as save:
            with self.assertRaisesRegex(ValueError, "precedes"):
                await adult_ingest.collect(reader, self.channel, self.store, job)
            save.assert_not_called()

    async def test_collect_uses_photo_caption_and_links_to_video(self):
        size = types.PhotoSize(type="m", w=320, h=200, size=100)
        photo = self.message(21, 99, "测试片名", photo=SimpleNamespace(sizes=[size]))
        video = self.message(22, 99, video=SimpleNamespace(attributes=[
            types.DocumentAttributeVideo(duration=125, w=320, h=200)]))
        self.store.enqueue(self.channel.id, adult_ingest.DESTINATION, [21, 22])
        job = self.store.pending(self.channel.id, adult_ingest.DESTINATION)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=self.channel),
                                 get_messages=AsyncMock(return_value=[photo, video]),
                                 download_media=AsyncMock(return_value=b"thumbnail"))
        with patch.object(adult_ingest, "complete_album", AsyncMock(return_value=[photo, video])), \
                patch.object(adult_ingest, "save_cover") as cover, \
                patch.object(adult_catalog, "save") as save:
            await adult_ingest.collect(reader, self.channel, self.store, job)
        cover.assert_called_once_with(b"thumbnail", self.channel.id, 22)
        self.assertEqual(save.call_args.args[:5], (self.channel.id, 22, "测试片名", 125, True))
        self.assertEqual(self.store.connection.execute("SELECT status FROM jobs").fetchone()[0], "sent")

    async def test_second_source_is_recorded_separately(self):
        channel = SimpleNamespace(id=3850586724, noforwards=False)
        self.store.initialize(channel.id, 20)
        video = self.message(21, video=SimpleNamespace(attributes=[]))
        self.store.enqueue(channel.id, adult_ingest.DESTINATION, [21])
        job = self.store.pending(channel.id, adult_ingest.DESTINATION)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=channel),
                                 get_messages=AsyncMock(return_value=[video]))
        with patch.object(adult_catalog, "save") as save:
            await adult_ingest.collect(reader, channel, self.store, job)
        self.assertEqual(save.call_args.args[:2], (channel.id, 21))

    async def test_photo_only_message_is_skipped(self):
        photo = self.message(21, photo=SimpleNamespace())
        self.store.enqueue(self.channel.id, adult_ingest.DESTINATION, [21])
        job = self.store.pending(self.channel.id, adult_ingest.DESTINATION)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=self.channel),
                                 get_messages=AsyncMock(return_value=[photo]))
        with patch.object(adult_catalog, "save") as save:
            await adult_ingest.collect(reader, self.channel, self.store, job)
        save.assert_not_called()
        self.assertEqual(self.store.connection.execute("SELECT status FROM jobs").fetchone()[0], "skipped")

    async def test_partial_or_protected_album_is_not_indexed(self):
        self.store.enqueue(self.channel.id, adult_ingest.DESTINATION, [11, 12])
        job = self.store.pending(self.channel.id, adult_ingest.DESTINATION)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=self.channel),
                                 get_messages=AsyncMock(return_value=[self.message(11), None]))
        with patch.object(adult_catalog, "save") as save:
            with self.assertRaises(ValueError):
                await adult_ingest.collect(reader, self.channel, self.store, job)
            save.assert_not_called()

    async def test_deleted_queued_message_fails_explicitly_without_indexing(self):
        self.store.enqueue(self.channel.id, adult_ingest.DESTINATION, [21])
        job = self.store.pending(self.channel.id, adult_ingest.DESTINATION)
        reader = SimpleNamespace(get_entity=AsyncMock(return_value=self.channel),
                                 get_messages=AsyncMock(return_value=[
                                     types.MessageEmpty(id=21, peer_id=types.PeerChannel(self.channel.id))]))
        with patch.object(adult_catalog, "save") as save:
            with self.assertRaisesRegex(ValueError, "unavailable"):
                await adult_ingest.collect(reader, self.channel, self.store, job)
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
