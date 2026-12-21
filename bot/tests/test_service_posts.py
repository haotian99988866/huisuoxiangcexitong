from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import uuid

import pymysql
from telethon import errors, types

import api_server
from db import get_conn
import service_posts as posts
from service_ingest import (
    ServiceStore, collect, download_post_media, listing_button_message_id,
    publish_listing, recover_missing_caption, scan,
)


class ServiceContactTests(unittest.TestCase):
    def test_filters_only_use_clean_unambiguous_explicit_fields(self):
        body = "位置：星汇\n户型：两房\n租金：350$ 8楼\n联系人：秘密联系人"
        def matches(**kwargs):
            return posts._matches(body, posts._filters(
                kwargs.get("query", ""), kwargs.get("layout", ""), kwargs.get("transaction", "all"),
                kwargs.get("min_price", ""), kwargs.get("max_price", ""), kwargs.get("price_status", "all")))
        self.assertTrue(matches(query="星汇", layout="两房", min_price="300", max_price="400"))
        self.assertFalse(matches(query="秘密联系人"))
        self.assertFalse(matches(min_price="351"))
        filters = posts._filters("", "", "rent", "100", "500", "all")
        self.assertFalse(posts._matches("出租：议价\n出售：300$", filters))
        self.assertFalse(posts._matches("租金：300$\n租金：400$", filters))
        self.assertFalse(posts._matches("租金：300-400$", filters))
        self.assertTrue(posts._matches("租金：300-400$", posts._filters("", "", "all", "", "", "unknown")))

    def test_extracts_labeled_sale_monthly_rent_and_khmer_price(self):
        body = ("车型：法拉利 488\n出售：178000$ 金边 现车\n"
                "月租：5000$ 出售：85000$金边 现车\n"
                "💵 -តម្លៃ90$ កក់១បង់១")
        self.assertEqual(posts.listing_attributes(body), [
            {"label": "车型", "value": "法拉利 488"},
            {"label": "出售", "value": "178000$ 金边 现车"},
            {"label": "月租", "value": "5000$"},
            {"label": "出售", "value": "85000$金边 现车"},
            {"label": "价格", "value": "90$"},
        ])

    def test_listing_fields_are_explicit_complete_and_contact_free(self):
        body = ("✅位置：#星汇\n✅户型：特惠单间\n✅租金：\n"
                "视频1️⃣3-13楼260$\n联系人：测试人 @example_contact\n"
                "面积：100平方米\n面积：100平方米\n租金：260$\n租金：280$")
        attributes = posts.listing_attributes(posts.clean_body(body))
        self.assertEqual(attributes, [
            {"label": "位置", "value": "#星汇"}, {"label": "户型", "value": "特惠单间"},
            {"label": "面积", "value": "100平方米"},
            {"label": "租金", "value": "260$"}, {"label": "租金", "value": "280$"},
        ])
        self.assertEqual(posts.listing_attributes("车型未知，面积未记录"), [])

    def test_contact_fields_and_channel_promotion_are_removed_without_losing_listing(self):
        body = ("地址：TL社区\n租金：800$\n户型：4房排屋\n家具齐全，拎包入住\n"
                "联系人：测试联系人 @example_contact\n电话：+855 12 345 678\n"
                "西港房源 🏠 西港公寓🏚️\n西港租车 🚗\n"
                "✈️看房联系：@example_contact\n"
                "【西港   别墅   🏡频道】👈关注\n"
                "【西港   公寓   🏨频道】👈关注\n"
                "【西港   租车   🚗频道】👈关注")
        self.assertEqual(posts.clean_body(body),
                         "地址：TL社区\n租金：800$\n户型：4房排屋\n家具齐全，拎包入住")

    def test_standalone_contacts_and_links_are_removed_but_prices_dates_and_floors_stay(self):
        body = ("租金800$，售价20000000 USD\n面积100平方米，视频3-13楼\n"
                "更新日期2026-10-01\nfirst.last@example.test\n+855 (12) 345-678\n"
                "https://example.test/contact\nhttps://maps.app.goo.gl/example\n@some_contact")
        self.assertEqual(posts.clean_body(body),
                         "租金800$，售价20000000 USD\n面积100平方米，视频3-13楼\n更新日期2026-10-01")

    def test_hidden_contact_entities_use_original_utf16_offsets(self):
        body = "🏠租金800$\n点我联系\nfirst.last@example.test\n面积100平方米"
        email = "first.last@example.test"
        entities = [types.MessageEntityTextUrl(
            offset=len(body[:body.index(value)].encode("utf-16-le")) // 2,
            length=len(value.encode("utf-16-le")) // 2, url="https://t.me/example_contact")
            for value in ("点我联系", email)]
        self.assertEqual(posts.clean_body(body, entities), "🏠租金800$\n\n面积100平方米")

    def test_property_features_and_vehicle_names_are_not_contact_fields(self):
        self.assertEqual(posts.clean_body("带电话门禁\n车型：奇瑞QQ\n年款：2026年"),
                         "带电话门禁\n车型：奇瑞QQ\n年款：2026年")


class ServicePostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = get_conn()
        database = "test_services_" + uuid.uuid4().hex[:16]
        with root.cursor() as cur:
            cur.execute(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4")

        def cleanup():
            with root.cursor() as cur:
                cur.execute(f"DROP DATABASE `{database}`")
            root.close()

        cls.addClassCleanup(cleanup)

        def connect():
            return pymysql.connect(
                host=root.host, port=root.port, user=root.user, password=root.password,
                database=database, charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)

        patcher = patch.object(posts, "get_conn", side_effect=connect)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        posts.ensure_tables()

    def setUp(self):
        conn = posts.get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM service_posts")
            conn.commit()
        finally:
            conn.close()

    def test_legacy_cleanup_is_persistent_and_preserves_media_and_disabled_status(self):
        conn = posts.get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO service_posts
                    (category,job_key,message_ids,body,media,published_at,enabled) VALUES
                    ('villas','old','[1]',%s,'[{"kind":"photo","filename":"2-1.jpg"}]',%s,1),
                    ('apartments','old','[2]',%s,'[]',%s,1),
                    ('rentals','old','[3]',%s,'[]',%s,0)""",
                            ("租金800$\n联系人：测试人 @example_contact", posts.START_AT.replace(tzinfo=None),
                             "电话：0123456789", posts.START_AT.replace(tzinfo=None),
                             "车型：SUV\n西港租车🚗", posts.START_AT.replace(tzinfo=None)))
            conn.commit()
            self.assertEqual(posts.clean_existing(), 3)
            self.assertEqual(posts.clean_existing(), 0)
            self.assertEqual(posts.catalog("apartments")["total"], 0)
            self.assertEqual(posts.catalog("rentals")["total"], 0)
            item = posts.catalog("villas")["items"][0]
            detail = posts.detail("villas", item["id"])
            self.assertEqual(detail["body"], "租金800$")
            self.assertEqual(detail["media_count"], 1)
            with conn.cursor() as cur:
                cur.execute("SELECT body FROM service_posts WHERE id=%s", (item["id"],))
                self.assertEqual(cur.fetchone()["body"], "租金800$")
        finally:
            conn.close()

    def test_caption_recovery_restores_only_the_matching_empty_record(self):
        posts.save("villas", "source:10", [10], "", [{"kind": "photo", "filename": "2-10.jpg"}], posts.START_AT)
        candidate = posts.missing_caption_candidates("villas")[0]
        with self.assertRaises(ValueError):
            posts.restore_missing_caption("villas", candidate["id"], "source:10", [11], "租金：800$")
        self.assertTrue(posts.restore_missing_caption("villas", candidate["id"], "source:10", [10],
                                                      "租金：800$\n联系人：测试人 @example_contact"))
        self.assertEqual(posts.detail("villas", candidate["id"])["body"], "租金：800$")
        self.assertFalse(posts.restore_missing_caption("villas", candidate["id"], "source:10", [10], "租金：900$"))
        self.assertFalse(posts.missing_caption_candidates("villas"))

    def test_historical_posts_stay_visible_idempotently_and_categories_are_isolated(self):
        for service in posts.SOURCES:
            posts.save(service, "source:10", [10], "真实介绍\n\n完整正文 @contact",
                       [{"kind": "photo", "filename": "2-10.jpg"}], posts.START_AT)
            posts.save(service, "source:10", [10], "重复请求", [], posts.START_AT)
            result = posts.catalog(service)
            self.assertEqual(result["total"], 1)
            item = result["items"][0]
            detail = posts.detail(service, item["id"])
            self.assertEqual(detail["body"], "真实介绍\n\n完整正文")
            self.assertEqual(detail["media"][0]["url"], f"/service-media/{item['id']}/0")
            self.assertNotIn("filename", str(detail))
            other = next(key for key in posts.SOURCES if key != service)
            self.assertIsNone(posts.detail(other, item["id"]))
        with self.assertRaises(ValueError):
            posts.save("villas", "old", [1], "旧消息", [], posts.START_AT - timedelta(seconds=1))

    def test_inputs_and_tenant_access_are_checked_before_storage(self):
        for service in (None, True, "news", "villas OR 1=1"):
            with self.assertRaises(ValueError):
                posts.catalog(service)
        for page in (True, 0, "1", 100001):
            with self.assertRaises(ValueError):
                posts.catalog("villas", page)
        client = api_server.app.test_client()
        with patch.object(api_server, "load_tenant", return_value={"venue_ids": [], "announcements_enabled": False}):
            for action in ("get_service_posts", "get_service_post"):
                self.assertEqual(client.post("/webhook", json={"action": action, "category": "bad"}).status_code, 400)
                self.assertEqual(client.post("/webhook?tenant=example", json={"action": action}).status_code, 403)
        self.assertEqual(client.get("/service-media/1/0?tenant=example").status_code, 403)
        with patch.object(posts, "catalog", side_effect=pymysql.OperationalError("offline")), \
                self.assertLogs("api_server", level="ERROR"):
            response = client.post("/webhook", json={"action": "get_service_posts", "category": "villas"})
            self.assertEqual(response.status_code, 503)

    def test_filter_covers_all_pages_and_api_validates_input(self):
        for index in range(42):
            body = f"位置：{'星汇' if index % 2 == 0 else '其他'}\n户型：两房\n租金：350$ 8楼"
            posts.save("apartments", f"search:{index}", [index], body, [], posts.START_AT + timedelta(seconds=index))
        first = posts.catalog("apartments", query="星汇", layout="两房", min_price="300", max_price="400")
        second = posts.catalog("apartments", 2, query="星汇", layout="两房", min_price="300", max_price="400")
        self.assertEqual((first["total"], first["pages"], len(first["items"]), len(second["items"])), (21, 2, 20, 1))
        self.assertEqual(posts.catalog("apartments", 999, query="星汇")["items"][0]["id"], second["items"][0]["id"])
        client = api_server.app.test_client()
        response = client.post("/webhook", json={"action": "get_service_posts", "category": "apartments", "query": "星汇"})
        self.assertEqual(response.json["total"], 21)
        for extra in ({"query": []}, {"min_price": "1 OR 1=1"}, {"min_price": "500", "max_price": "100"},
                      {"transaction": "sale"}, {"price_status": "unknown", "max_price": "300"}):
            response = client.post("/webhook", json={"action": "get_service_posts", "category": "apartments", **extra})
            self.assertEqual(response.status_code, 400)

    def test_filter_crosses_internal_scan_batches(self):
        conn = posts.get_conn()
        try:
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO service_posts
                    (category,job_key,message_ids,body,media,published_at,enabled)
                    VALUES ('villas',%s,'[]',%s,'[]',%s,1)""",
                    [(f"batch:{index}", "户型：两房\n租金：350$", posts.START_AT.replace(tzinfo=None))
                     for index in range(205)])
            conn.commit()
        finally:
            conn.close()
        result = posts.catalog("villas", 999, layout="两房")
        self.assertEqual((result["total"], result["pages"], result["page"], len(result["items"])), (205, 11, 11, 5))

    def test_service_video_range_and_missing_media(self):
        client = api_server.app.test_client()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "2-10.mp4"
            path.write_bytes(b"0123456789")
            with patch.object(posts, "media_file", return_value={"kind": "video", "filename": path.name}), \
                    patch.object(posts, "local_media_path", return_value=path):
                response = client.get("/service-media/1/0", headers={"Range": "bytes=2-5"})
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.data, b"2345")
                self.assertEqual(response.headers["Cache-Control"], "private, no-store")
                response.close()
                path.unlink()
                self.assertEqual(client.get("/service-media/1/0").status_code, 503)
        with patch.object(posts, "media_file", return_value=None):
            self.assertEqual(client.get("/service-media/1/0").status_code, 404)


class ServiceIngestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = ServiceStore(self.directory / "jobs.sqlite3")
        self.store.ensure_caption_checks()
        self.addCleanup(self.store.close)
        self.channel = SimpleNamespace(id=2, noforwards=False)
        self.store.initialize(2, 200)

    def message(self, ident, date=None, group=None):
        return SimpleNamespace(id=ident, date=date or posts.START_AT, grouped_id=group,
                               noforwards=False, message="完整介绍 @contact")

    async def immediate(self, operation):
        return await operation()

    async def test_history_cutoff_is_inclusive_and_restart_keeps_progress(self):
        messages = [self.message(9, posts.START_AT - timedelta(seconds=1)), self.message(10), self.message(11)]
        async def iterate(*args, **kwargs):
            self.options = kwargs
            for message in messages:
                yield message
        reader = SimpleNamespace(iter_messages=iterate)
        with patch.object(self.store, "request", side_effect=self.immediate):
            await scan(reader, self.channel, "villas", self.store, historical=True)
        job = self.store.pending(2, "villas")
        self.assertEqual(job["message_ids"], "[10]")
        self.assertEqual(self.options["offset_date"], posts.START_AT - timedelta(seconds=1))
        self.assertEqual(self.store.cursor(2)["history"], 11)
        reopened = ServiceStore(self.directory / "jobs.sqlite3")
        try:
            self.assertEqual(reopened.cursor(2)["history"], 11)
            self.assertEqual(reopened.cursor(2)["complete"], 1)
        finally:
            reopened.close()

    async def test_full_batch_defers_last_group_instead_of_truncating_album(self):
        async def iterate(*args, **kwargs):
            for ident in range(1, 51):
                yield self.message(ident, group=500 if ident == 50 else None)
        reader = SimpleNamespace(iter_messages=iterate)
        with patch.object(self.store, "request", side_effect=self.immediate):
            await scan(reader, self.channel, "villas", self.store, historical=True)
        self.assertEqual(self.store.cursor(2)["history"], 49)
        self.assertIsNone(self.store.connection.execute("SELECT * FROM jobs WHERE job_key='50'").fetchone())

    async def test_whole_album_and_original_text_saved_once_without_telegram_posts(self):
        messages = [self.message(10, group=123), self.message(11, group=123)]
        self.store.enqueue(2, "villas", [10, 11], posts.START_AT.timestamp())
        job = self.store.pending(2, "villas")
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=messages),
                                 get_entity=AsyncMock(return_value=self.channel))
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch("service_ingest.complete_album", AsyncMock(return_value=messages)), \
                patch("service_ingest.download_post_media", AsyncMock(return_value=[
                    {"kind": "photo", "filename": "2-10.jpg"}, {"kind": "video", "filename": "2-11.mp4"}])), \
                patch.object(posts, "save") as save:
            await collect(reader, self.channel, "villas", self.store, job)
        self.assertEqual(save.call_args.args[2], [10, 11])
        self.assertEqual(save.call_args.args[3], "完整介绍\n\n完整介绍")
        self.assertIsNone(self.store.pending(2, "villas"))

    async def test_live_listing_is_published_to_owned_channel_after_index(self):
        messages = [self.message(10)]
        self.store.enqueue(2, "villas", [10], posts.START_AT.timestamp())
        job = self.store.pending(2, "villas")
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=messages),
                                 get_entity=AsyncMock(return_value=self.channel))
        bot = SimpleNamespace(send_file=AsyncMock(return_value=SimpleNamespace(id=88)),
                              send_message=AsyncMock())
        target = SimpleNamespace(id=posts.TARGETS["villas"][2])
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch("service_ingest.download_post_media", AsyncMock(return_value=[
                    {"kind": "photo", "filename": "2-10.jpg"}])), \
                patch.object(posts, "save") as save, \
                patch.object(posts, "local_media_path", side_effect=lambda name: self.directory / name), \
                patch.object(posts, "post_id_for", return_value=7):
            (self.directory / "2-10.jpg").write_bytes(b"photo")
            await collect(reader, self.channel, "villas", self.store, job, bot=bot, target=target)
        save.assert_called_once()
        bot.send_file.assert_awaited()
        self.assertEqual(bot.send_file.call_args.kwargs["caption"], "完整介绍")
        self.assertNotIn("@contact", bot.send_file.call_args.kwargs["caption"])
        self.assertEqual(
            [button.text for row in bot.send_file.call_args.kwargs["buttons"] for button in row],
            ["推荐服务", "昊天西港信息服务", "西港外送", "西港会所", "金边外送",
             "小程序", "吉隆坡外送", "联系昊天"])
        row = self.store.connection.execute("SELECT status,result_ids FROM jobs").fetchone()
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["result_ids"], "[88]")

    async def test_album_listing_puts_navigation_buttons_on_followup_text(self):
        photo = self.directory / "a.jpg"
        video = self.directory / "b.mp4"
        photo.write_bytes(b"photo")
        video.write_bytes(b"video")
        bot = SimpleNamespace(
            send_file=AsyncMock(return_value=[SimpleNamespace(id=88), SimpleNamespace(id=89)]),
            send_message=AsyncMock(return_value=SimpleNamespace(id=90)))
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch.object(posts, "local_media_path", side_effect=lambda name: self.directory / name):
            result = await publish_listing(
                bot, SimpleNamespace(id=1), self.store, "户型：两房",
                [{"kind": "photo", "filename": "a.jpg"}, {"kind": "video", "filename": "b.mp4"}])
        self.assertEqual(result, [88, 89, 90])
        self.assertIsNone(bot.send_file.call_args.kwargs["buttons"])
        self.assertEqual(
            [button.text for row in bot.send_message.call_args.kwargs["buttons"] for button in row],
            ["推荐服务", "昊天西港信息服务", "西港外送", "西港会所", "金边外送",
             "小程序", "吉隆坡外送", "联系昊天"])
        self.assertEqual(listing_button_message_id([
            SimpleNamespace(id=88, message=""),
            SimpleNamespace(id=89, message=""),
            SimpleNamespace(id=90, message="户型：两房"),
        ]), 90)

    async def test_paused_live_listing_is_indexed_without_channel_publish(self):
        messages = [self.message(10)]
        self.store.enqueue(2, "villas", [10], posts.START_AT.timestamp())
        job = self.store.pending(2, "villas")
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=messages),
                                 get_entity=AsyncMock(return_value=self.channel))
        bot = SimpleNamespace(send_file=AsyncMock(), send_message=AsyncMock())
        with self.store.connection:
            self.store.connection.execute(
                "INSERT INTO service_settings(key,value) VALUES('channel_publish_paused',1)")
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch("service_ingest.download_post_media", AsyncMock(return_value=[])), \
                patch.object(posts, "save") as save:
            await collect(reader, self.channel, "villas", self.store, job,
                          bot=bot, target=SimpleNamespace(id=1))
        save.assert_called_once()
        bot.send_file.assert_not_called()
        bot.send_message.assert_not_called()
        self.assertEqual(self.store.connection.execute("SELECT status FROM jobs").fetchone()[0], "sent")

    async def test_historical_listing_is_indexed_without_channel_publish(self):
        messages = [self.message(10)]
        self.store.enqueue(2, "villas", [10], posts.START_AT.timestamp(), is_backfill=True)
        job = self.store.pending(2, "villas")
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=messages),
                                 get_entity=AsyncMock(return_value=self.channel))
        bot = SimpleNamespace(send_file=AsyncMock(), send_message=AsyncMock())
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch("service_ingest.download_post_media", AsyncMock(return_value=[])), \
                patch.object(posts, "save"):
            await collect(reader, self.channel, "villas", self.store, job,
                          bot=bot, target=SimpleNamespace(id=1))
        bot.send_file.assert_not_called()
        bot.send_message.assert_not_called()
        self.assertEqual(self.store.connection.execute("SELECT status FROM jobs").fetchone()[0], "sent")

    async def test_channel_backfill_publishes_saved_listing_and_skips_completed(self):
        from service_ingest import publish_channel_backfill
        media_path = self.directory / "villa.jpg"
        media_path.write_bytes(b"photo")
        row = {"id": 15, "job_key": "2:10", "body": "户型：两房\n联系人：秘密",
               "media": [{"kind": "photo", "filename": "villa.jpg"}],
               "published_at": posts.CHANNEL_BACKFILL_START.replace(tzinfo=None), "enabled": 1}
        self.store.queue_channel_backfill("villas", [row])
        item = self.store.pending_channel_backfill("villas")
        bot = SimpleNamespace(send_file=AsyncMock(return_value=SimpleNamespace(id=91)),
                              send_message=AsyncMock(return_value=SimpleNamespace(id=92)))
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch.object(posts, "channel_post", return_value=row), \
                patch.object(posts, "local_media_path", return_value=media_path):
            await publish_channel_backfill(bot, SimpleNamespace(id=1), self.store, "villas", item)
        bot.send_file.assert_awaited()
        self.assertEqual(bot.send_file.call_args.kwargs["caption"], "户型：两房")
        self.assertEqual(
            [len(row) for row in bot.send_file.call_args.kwargs["buttons"]], [2, 3, 3])
        bot.send_message.assert_not_called()
        done = self.store.connection.execute(
            "SELECT status,result_ids FROM service_channel_posts WHERE post_id=15").fetchone()
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result_ids"], "[91]")
        self.store.queue_channel_backfill("villas", [row])
        self.assertIsNone(self.store.pending_channel_backfill("villas"))

    async def test_caption_recovery_checks_whole_album_and_persists_retry_delay(self):
        messages = [self.message(10, group=123), self.message(11, group=123)]
        messages[0].message = ""
        messages[1].message = "租金：800$\n联系人：测试人 @example_contact"
        candidate = {"id": 42, "job_key": "2:10,11", "message_ids": "[10, 11]"}
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=messages))
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch("service_ingest.complete_album", AsyncMock(return_value=messages)), \
                patch.object(posts, "missing_caption_candidates", return_value=[candidate]), \
                patch.object(posts, "restore_missing_caption", return_value=True) as restore:
            await recover_missing_caption(reader, self.channel, "villas", self.store)
            await recover_missing_caption(reader, self.channel, "villas", self.store)
        reader.get_messages.assert_awaited_once()
        restore.assert_called_once_with("villas", 42, "2:10,11", [10, 11], "租金：800$")
        self.assertGreater(self.store.deadline(), __import__("time").time() + 59)
        reopened = ServiceStore(self.directory / "jobs.sqlite3")
        try:
            self.assertFalse(reopened.caption_due(2, "2:10,11"))
        finally:
            reopened.close()

    async def test_caption_recovery_rejects_missing_or_protected_messages(self):
        candidate = {"id": 42, "job_key": "2:10", "message_ids": "[10]"}
        for messages in ([None], [self.message(10)]):
            if messages[0]:
                messages[0].noforwards = True
            reader = SimpleNamespace(get_messages=AsyncMock(return_value=messages))
            with patch.object(self.store, "request", side_effect=self.immediate), \
                    patch.object(posts, "missing_caption_candidates", return_value=[candidate]), \
                    patch.object(posts, "restore_missing_caption") as restore, \
                    patch.object(self.store, "caption_due", return_value=True):
                with self.assertRaises(ValueError):
                    await recover_missing_caption(reader, self.channel, "villas", self.store)
            restore.assert_not_called()
            self.assertFalse(self.store.caption_due(2, "2:10"))

    async def test_protected_or_missing_album_never_downloads_or_publishes(self):
        self.store.enqueue(2, "villas", [10, 11], posts.START_AT.timestamp())
        job = self.store.pending(2, "villas")
        for messages in ([self.message(10), None], [self.message(10), self.message(11)]):
            reader = SimpleNamespace(get_messages=AsyncMock(return_value=messages),
                                     get_entity=AsyncMock(return_value=self.channel))
            self.channel.noforwards = messages[1] is not None
            with patch.object(self.store, "request", side_effect=self.immediate), \
                    patch("service_ingest.download_post_media") as download, \
                    patch.object(posts, "save") as save:
                with self.assertRaises(ValueError):
                    await collect(reader, self.channel, "villas", self.store, job)
                download.assert_not_called()
                save.assert_not_called()

    async def test_flood_wait_deadline_survives_restart(self):
        operation = AsyncMock(side_effect=errors.FloodWaitError(request=None, capture=60))
        with self.assertRaises(errors.FloodWaitError):
            await self.store.request(operation)
        reopened = ServiceStore(self.directory / "jobs.sqlite3")
        try:
            import time
            self.assertGreater(reopened.deadline(), time.time() + 59)
        finally:
            reopened.close()

    async def test_new_messages_take_priority_over_historical_queue(self):
        self.store.enqueue(2, "villas", [10], posts.START_AT.timestamp(), is_backfill=True)
        async def iterate(*args, **kwargs):
            self.assertEqual(kwargs["min_id"], 200)
            yield self.message(201)
        with patch.object(self.store, "request", side_effect=self.immediate):
            await scan(SimpleNamespace(iter_messages=iterate), self.channel, "villas", self.store, historical=False)
        self.assertEqual(self.store.pending(2, "villas")["message_ids"], "[201]")
        self.assertEqual(self.store.cursor(2)["live"], 201)

    async def test_each_album_file_download_uses_persistent_pacing(self):
        messages = [SimpleNamespace(id=ident, photo=True, video=None, gif=None,
                                    file=SimpleNamespace(size=4, mime_type="image/jpeg"))
                    for ident in (10, 11)]
        async def download(message, *, file):
            Path(file).write_bytes(b"data")
        request = AsyncMock(side_effect=self.immediate)
        media = await download_post_media(SimpleNamespace(download_media=download), messages, 2,
                                          lambda name: self.directory / name, request=request)
        self.assertEqual(request.await_count, 2)
        self.assertEqual([item["filename"] for item in media], ["2-10.jpg", "2-11.jpg"])

    async def test_contact_only_post_is_skipped_instead_of_creating_empty_card(self):
        message = self.message(10)
        message.message = "联系人：测试人 @example_contact\n电话：0123456789"
        self.store.enqueue(2, "villas", [10], posts.START_AT.timestamp())
        job = self.store.pending(2, "villas")
        reader = SimpleNamespace(get_messages=AsyncMock(return_value=[message]),
                                 get_entity=AsyncMock(return_value=self.channel))
        with patch.object(self.store, "request", side_effect=self.immediate), \
                patch("service_ingest.download_post_media", AsyncMock(return_value=[])), \
                patch.object(posts, "save") as save, \
                self.assertLogs("service_ingest", level="WARNING"):
            await collect(reader, self.channel, "villas", self.store, job)
        save.assert_not_called()
        self.assertEqual(self.store.connection.execute("SELECT status FROM jobs").fetchone()[0], "skipped")
