import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from PIL import Image
import pymysql
from telethon import types

import api_server
import model_photos as catalog
import model_photo_ingest as ingest


class ModelPhotoTests(unittest.TestCase):
    def row(self):
        return {
            "message_id": 21, "title": "作品", "body": "作品介绍",
            "media": json.dumps([
                {"type": "video", "message_id": 21, "thumb": None, "duration": 30},
                {"type": "photo", "message_id": 22, "file": "22-photo.jpg", "thumb": "22-thumb.jpg"},
            ]),
            "photo_count": 1, "video_count": 1, "published_at": datetime(2026, 12, 3),
        }

    def test_collection_cover_and_detail_links(self):
        result = catalog.serialize(self.row(), detail=True)
        self.assertEqual(result["cover"], "model-photos/21/media/1?thumb=1")
        self.assertEqual(result["media"][0]["url"], "https://t.me/jpmtTG/21")
        self.assertEqual(result["media"][1]["url"], "model-photos/21/media/1")
        self.assertNotIn("file", result["media"][1])
        self.assertNotIn("media", catalog.serialize(self.row()))

    def test_invalid_queries_and_paths_do_not_access_database(self):
        with patch.object(catalog, "get_conn") as connect:
            for value in (True, 0, "1", 10001):
                with self.assertRaises(ValueError):
                    catalog.catalog(page=value)
            for value in ("other", [], None):
                with self.assertRaises(ValueError):
                    catalog.catalog(kind=value)
            for value in (True, [], None, "字" * 51):
                with self.assertRaises(ValueError):
                    catalog.catalog(query=value)
            with self.assertRaises(ValueError):
                catalog.detail(True)
            connect.assert_not_called()
        for value in ("../1-photo.jpg", "1-video.mp4", "0-thumb.jpg"):
            with self.assertRaises(ValueError):
                catalog.image_path(value)

    def test_pictures_are_resized_and_metadata_removed(self):
        original = io.BytesIO()
        Image.new("RGB", (2400, 1200), "white").save(original, "JPEG")
        with tempfile.TemporaryDirectory() as folder, patch.object(
            catalog, "image_path", side_effect=lambda name: Path(folder) / name
        ):
            ingest.save_picture(original.getvalue(), 22)
            with Image.open(Path(folder) / "22-photo.jpg") as image:
                self.assertEqual(image.size, (1920, 960))
            with Image.open(Path(folder) / "22-thumb.jpg") as image:
                self.assertEqual(image.size, (480, 240))
            self.assertEqual(list(Path(folder).glob("*.part")), [])


class ModelPhotoApiTests(unittest.TestCase):
    def setUp(self):
        self.client = api_server.app.test_client()

    def test_catalog_filters_errors_and_missing_detail(self):
        with patch.object(catalog, "catalog", return_value={"items": []}) as lookup:
            response = self.client.post("/webhook", json={
                "action": "get_model_photos", "page": 2, "kind": "photos", "query": "自然"})
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            lookup.assert_called_once_with(2, "photos", query="自然")
        with patch.object(catalog, "detail", return_value=None):
            self.assertEqual(self.client.post("/webhook", json={
                "action": "get_model_photo", "id": 21}).status_code, 404)
        self.assertEqual(self.client.post("/webhook", json={
            "action": "get_model_photos", "kind": "invalid"}).status_code, 400)
        self.assertEqual(self.client.post("/webhook", json={
            "action": "get_model_photos", "query": ["invalid"]}).status_code, 400)
        with patch.object(catalog, "catalog", side_effect=pymysql.OperationalError("offline")):
            self.assertEqual(self.client.post("/webhook", json={
                "action": "get_model_photos"}).status_code, 503)

    def test_tenant_cannot_read_catalog_detail_or_images(self):
        with patch.object(api_server, "load_tenant", return_value={"venue_ids": [1]}), \
                patch.object(catalog, "catalog") as lookup, patch.object(catalog, "media_path") as media:
            for action in ("get_model_photos", "get_model_photo"):
                self.assertEqual(self.client.post("/webhook?tenant=test-shop", json={
                    "action": action, "id": 21}).status_code, 403)
            self.assertEqual(self.client.get("/model-photos/21/media/0?tenant=test-shop").status_code, 403)
            lookup.assert_not_called()
            media.assert_not_called()

    def test_media_only_serves_indexed_images_and_reports_missing_files(self):
        with patch.object(catalog, "media_path", return_value=None):
            self.assertEqual(self.client.get("/model-photos/21/media/0").status_code, 404)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "image.jpg"
            with patch.object(catalog, "media_path", return_value=path):
                self.assertEqual(self.client.get("/model-photos/21/media/0").status_code, 503)
                Image.new("RGB", (10, 10)).save(path)
                response = self.client.get("/model-photos/21/media/0")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, "image/jpeg")
                response.close()


class ModelIngestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = ingest.ModelStore(Path(folder.name) / "jobs.sqlite3")
        self.addCleanup(self.store.close)
        self.store.initialize(catalog.SOURCE_ID, 20)
        self.date = datetime.now(timezone.utc) - timedelta(minutes=2)
        self.store.activation = lambda: self.date.timestamp() - 1
        self.channel = SimpleNamespace(id=catalog.SOURCE_ID, noforwards=False)

        async def request(operation):
            return await operation()
        self.store.request = request
        self.reader = SimpleNamespace(
            get_entity=AsyncMock(return_value=self.channel),
            get_messages=AsyncMock(), download_media=AsyncMock(return_value=b"image"))

    def message(self, ident, *, photo=False, video=False, group=None):
        document = SimpleNamespace(thumbs=[], attributes=[
            types.DocumentAttributeVideo(duration=5, w=1920, h=1080)]) if video else None
        return SimpleNamespace(
            id=ident, photo=SimpleNamespace() if photo else None, video=document,
            message="写真作品", entities=[], grouped_id=group, date=self.date, noforwards=False)

    def job(self, ids):
        self.store.enqueue(catalog.SOURCE_ID, "adult", ids, self.date.timestamp())
        return self.store.pending(catalog.SOURCE_ID, "adult")

    async def test_photo_and_video_album_becomes_one_work_without_video_download(self):
        messages = [self.message(21, photo=True, group=9), self.message(22, video=True, group=9)]
        self.reader.get_messages.return_value = messages
        with patch.object(ingest, "complete_album", AsyncMock(return_value=messages)), \
                patch.object(ingest, "save_picture"), patch.object(catalog, "save") as save:
            await ingest.collect(self.reader, self.channel, self.store, self.job([21, 22]))
        self.assertEqual(save.call_count, 1)
        self.assertEqual(save.call_args.args[0], 21)
        self.assertEqual([item["type"] for item in save.call_args.args[3]], ["photo", "video"])
        self.reader.download_media.assert_awaited_once_with(messages[0], file=bytes)
        self.assertEqual(self.store.connection.execute("SELECT status FROM jobs").fetchone()[0], "sent")

    async def test_single_photo_and_video_are_supported(self):
        for is_video in (False, True):
            with self.subTest(video=is_video):
                with self.store.connection:
                    self.store.connection.execute("DELETE FROM jobs")
                message = self.message(21, photo=not is_video, video=is_video)
                self.reader.get_messages.return_value = [message]
                self.reader.download_media.reset_mock()
                with patch.object(ingest, "save_picture"), patch.object(catalog, "save") as save:
                    await ingest.collect(self.reader, self.channel, self.store, self.job([21]))
                self.assertEqual(save.call_args.args[3][0]["type"], "video" if is_video else "photo")
                if is_video:
                    self.reader.download_media.assert_not_awaited()

    async def test_pre_activation_and_deleted_members_are_not_collected(self):
        message = self.message(21, photo=True)
        message.date = self.date - timedelta(seconds=2)
        self.reader.get_messages.return_value = [message]
        with patch.object(catalog, "save") as save:
            with self.assertRaisesRegex(ValueError, "precedes activation"):
                await ingest.collect(self.reader, self.channel, self.store, self.job([21]))
            self.reader.get_messages.return_value = [None]
            with self.assertRaisesRegex(ValueError, "unavailable"):
                await ingest.collect(self.reader, self.channel, self.store, self.store.pending(
                    catalog.SOURCE_ID, "adult"))
            save.assert_not_called()
        self.reader.download_media.assert_not_awaited()

    async def test_scan_skips_album_crossing_initial_boundary(self):
        old = self.message(20, photo=True, group=9)
        new = self.message(21, video=True, group=9)

        async def iterate(channel, **options):
            self.assertEqual(options, {"limit": 50, "min_id": 20, "reverse": True})
            yield new

        self.reader.iter_messages = iterate
        with patch("adult_ingest.complete_album", AsyncMock(return_value=[old, new])):
            await ingest.scan(self.reader, self.channel, self.store)
        self.assertIsNone(self.store.pending(catalog.SOURCE_ID, "adult"))
        self.assertEqual(self.store.cursor(catalog.SOURCE_ID)["live"], 21)

    async def test_activation_and_cursor_survive_restart(self):
        path = Path(self.store.connection.execute("PRAGMA database_list").fetchone()[2])
        other = ingest.ModelStore(path)
        self.addCleanup(other.close)
        with patch.object(ingest.time, "time", return_value=1000.25):
            other.activate()
        self.assertEqual(other.activation(), 1001)
        self.assertEqual(other.cursor(catalog.SOURCE_ID)["boundary"], 20)
        with patch.object(ingest.time, "time", return_value=2000):
            other.activate()
        self.assertEqual(other.activation(), 1001)


class ModelDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = catalog.get_conn()
        cls.database = "test_model_" + uuid.uuid4().hex[:16]
        with cls.root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{cls.database}` CHARACTER SET utf8mb4")
        cls.addClassCleanup(cls.cleanup_database)

        def connect():
            return pymysql.connect(host=cls.root.host, port=cls.root.port, user=cls.root.user,
                                   password=cls.root.password, database=cls.database, charset="utf8mb4",
                                   cursorclass=pymysql.cursors.DictCursor)
        patcher = patch.object(catalog, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    @classmethod
    def cleanup_database(cls):
        with cls.root.cursor() as cur:
            cur.execute(f"DROP DATABASE `{cls.database}`")
        cls.root.close()

    def test_idempotent_save_filters_pagination_and_media_lookup(self):
        catalog.ensure_tables()
        catalog.ensure_tables()
        photo = [{"type": "photo", "message_id": 21, "file": "21-photo.jpg", "thumb": "21-thumb.jpg"}]
        video = [{"type": "video", "message_id": 22, "thumb": None, "duration": 5}]
        for ident, media in ((21, photo), (22, video), (21, photo)):
            catalog.save(ident, "作品", "介绍", media, datetime(2026, 12, 3))
        self.assertEqual(catalog.catalog()["total"], 2)
        self.assertEqual(catalog.catalog(kind="photos")["items"][0]["id"], 21)
        self.assertEqual(catalog.catalog(kind="videos")["items"][0]["id"], 22)
        self.assertEqual(catalog.catalog(page=2)["items"], [])
        self.assertIsNone(catalog.detail(23))
        self.assertEqual(catalog.detail(21)["media"][0]["type"], "photo")
        self.assertIsNone(catalog.media_path(22, 0))
        self.assertIsNone(catalog.media_path(21, 1))
        self.assertEqual(catalog.media_path(21, 0).name, "21-photo.jpg")

    def test_search_matches_title_or_body_with_filters_and_pagination(self):
        catalog.ensure_tables()
        photo = [{"type": "photo", "message_id": 101, "file": "101-photo.jpg"}]
        video = [{"type": "video", "message_id": 102, "duration": 30}]
        catalog.save(101, "自然光作品", "室内人像", photo, datetime(2026, 12, 3))
        catalog.save(102, "影像作品", "自然光下的镜头", video, datetime(2026, 12, 3))
        catalog.save(103, "符号%_!作品", "特殊关键词", photo, datetime(2026, 12, 3))
        with patch.object(catalog, "PAGE_SIZE", 1):
            first = catalog.catalog(query=" 自然光 ")
            second = catalog.catalog(page=2, query="自然光")
        self.assertEqual(first["total"], 2)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["items"][0]["id"], 102)
        self.assertEqual(second["items"][0]["id"], 101)
        self.assertFalse(second["has_more"])
        self.assertEqual(catalog.catalog(kind="photos", query="自然光")["items"][0]["id"], 101)
        self.assertEqual(catalog.catalog(kind="videos", query="自然光")["items"][0]["id"], 102)
        self.assertEqual(catalog.catalog(query="%_!")["total"], 1)
        self.assertEqual(catalog.catalog(query="' OR 1=1 --")["total"], 0)
        self.assertEqual(catalog.catalog(query="不存在的名字")["total"], 0)
        self.assertEqual(catalog.catalog(query="   "), catalog.catalog())
